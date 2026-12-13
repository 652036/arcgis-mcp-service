using System.Buffers;
using System.Buffers.Text;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Framework;
using ArcGIS.Desktop.Framework.Threading.Tasks;
using ArcGIS.Desktop.Layouts;
using ArcGIS.Desktop.Mapping;
using ArcGISProMcp.AddIn.Events;

namespace ArcGISProMcp.AddIn.Bridge;

internal static class ProContext
{
    internal static Task<string> CaptureProjectUriAsync() =>
        QueuedTask.Run(() => ProjectIdentity.Canonicalize(Project.Current?.URI));

    internal static async Task<ProContextSnapshot> CaptureAsync(
        ProEventController events,
        Action<string?>? confirmProjectUri = null)
    {
        for (var attempt = 0; attempt < 2; attempt++)
        {
            var generations = events.Generations;
            var captured = await QueuedTask.Run(() => Capture(generations, confirmProjectUri)).ConfigureAwait(false);
            if (generations == events.Generations)
            {
                return captured;
            }
        }

        throw new ApiException(409, "context_busy", "The active ArcGIS Pro context changed; retry the snapshot.");
    }

    internal static ProContextSnapshot Capture(
        ContextGenerations generations,
        Action<string?>? confirmProjectUri = null)
    {
        var project = CaptureStep("project", () => Project.Current);
        confirmProjectUri?.Invoke(project?.URI);
        var activeTablePane = CaptureStep(
            "active_table_pane",
            () => FrameworkApplication.Panes.ActivePane as ITablePane);
        var activeTableMember = CaptureStep("active_table_member", () => activeTablePane?.MapMember);
        var layoutView = CaptureStep("layout_view", () => LayoutView.Active);
        var mapView = CaptureStep("map_view", () => layoutView?.ActivatedMapView ?? MapView.Active);
        var map = CaptureStep("map", () => mapView?.Map ?? activeTableMember?.Map);
        IReadOnlyList<Layer> selectedLayers = mapView is null
            ? Array.Empty<Layer>()
            : CaptureStep("selected_layers", () => mapView.GetSelectedLayers());
        var activeLayer = selectedLayers.FirstOrDefault();
        var selectionLayers = map is null
            ? new List<LayerSelectionSnapshot>()
            : CaptureStep("selection_snapshot", () =>
            {
                var rawSelections = map.GetSelection().ToDictionary();
                var nonEmpty = new List<KeyValuePair<MapMember, List<long>>>(rawSelections.Count);
                foreach (var pair in rawSelections)
                {
                    if (pair.Value.Count > 0)
                    {
                        nonEmpty.Add(pair);
                    }
                }

                nonEmpty.Sort(static (left, right) => StringComparer.Ordinal.Compare(left.Key.URI, right.Key.URI));
                var result = new List<LayerSelectionSnapshot>(nonEmpty.Count);
                foreach (var pair in nonEmpty)
                {
                    var ids = new long[pair.Value.Count];
                    pair.Value.CopyTo(ids, 0);
                    Array.Sort(ids);
                    result.Add(new LayerSelectionSnapshot(
                        pair.Key.URI,
                        pair.Key.Name,
                        ids.Length,
                        OidSelectionDigest.ComputeLayerPreSorted(pair.Key.URI, ids)));
                }

                return result;
            });

        var camera = mapView is null ? null : CaptureStep("camera", () => mapView.Camera);
        var time = mapView is null ? null : CaptureStep("time", () => mapView.Time);
        var totalSelected = selectionLayers.Sum(item => item.Count);
        var activeViewType = activeTablePane is not null
            ? "table"
            : layoutView is not null
                ? "layout"
                : mapView is not null
                    ? "map"
                    : "none";
        var activeViewUri = activeTableMember?.URI ?? layoutView?.Layout.URI ?? map?.URI;
        return CaptureStep("snapshot", () => new ProContextSnapshot(
            ProjectIdentity.Canonicalize(project?.URI),
            project?.Name ?? string.Empty,
            project?.ReadOnly ?? true,
            activeViewType,
            activeViewUri,
            map?.Name,
            map?.URI,
            camera is null
                ? null
                : new CameraSnapshot(
                    FiniteOrNull(camera.X),
                    FiniteOrNull(camera.Y),
                    FiniteOrNull(camera.Z),
                    FiniteOrNull(camera.Scale),
                    FiniteOrNull(camera.Heading),
                    FiniteOrNull(camera.Pitch),
                    FiniteOrNull(camera.Roll),
                    camera.SpatialReference?.Wkid ?? 0,
                    camera.SpatialReference?.Name),
            activeLayer is null
                ? null
                : new ActiveLayerSnapshot(activeLayer.URI, activeLayer.Name, activeLayer.GetType().Name),
            selectedLayers.Count,
            new SelectionSnapshot(
                totalSelected,
                OidSelectionDigest.ComputeAggregatePreSorted(selectionLayers),
                selectionLayers),
            time is null
                ? null
                : new TimeRangeSnapshot(FormatTime(time.Start), FormatTime(time.End)),
            generations.ContextGeneration,
            generations.SelectionGeneration,
            generations.EditGeneration,
            generations.DrawGeneration));
    }

    private static string? FormatTime(DateTime? value) =>
        value?.ToUniversalTime().ToString("O", System.Globalization.CultureInfo.InvariantCulture);

    private static double? FiniteOrNull(double value) => double.IsFinite(value) ? value : null;

    private static T CaptureStep<T>(string step, Func<T> capture)
    {
        try
        {
            return capture();
        }
        catch (ApiException)
        {
            throw;
        }
        catch (Exception ex)
        {
            throw new ApiException(
                500,
                $"context_{step}_failed",
                $"Context capture failed at {step} ({ex.GetType().Name}).");
        }
    }
}

internal static class OidSelectionDigest
{
    private const int StackBufferSize = 4096;
    private const int MaxFormattedInt64WithNewline = 21; // "-9223372036854775808\n"

    internal static string ComputeLayer(string layerUri, IEnumerable<long> objectIds)
    {
        long[] sorted;
        if (objectIds is ICollection<long> collection)
        {
            sorted = new long[collection.Count];
            collection.CopyTo(sorted, 0);
        }
        else
        {
            sorted = objectIds.ToArray();
        }

        Array.Sort(sorted);
        return ComputeLayerPreSorted(layerUri, sorted);
    }

    internal static string ComputeLayerPreSorted(string layerUri, ReadOnlySpan<long> sortedObjectIds)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        Span<byte> buffer = stackalloc byte[StackBufferSize];
        var buffered = 0;

        AppendUtf8String(hash, buffer, ref buffered, layerUri);
        AppendByte(hash, buffer, ref buffered, 0);

        for (var i = 0; i < sortedObjectIds.Length; i++)
        {
            if (buffer.Length - buffered < MaxFormattedInt64WithNewline)
            {
                hash.AppendData(buffer[..buffered]);
                buffered = 0;
            }

            if (!Utf8Formatter.TryFormat(sortedObjectIds[i], buffer[buffered..], out var written))
            {
                throw new InvalidOperationException("Failed to format Int64 object ID into UTF-8 buffer.");
            }

            buffered += written;
            buffer[buffered++] = (byte)'\n';
        }

        if (buffered > 0)
        {
            hash.AppendData(buffer[..buffered]);
        }

        return FinalizeHex(hash);
    }

    internal static string ComputeAggregate(IEnumerable<LayerSelectionSnapshot> layers)
    {
        var sorted = layers.OrderBy(item => item.LayerUri, StringComparer.Ordinal).ToArray();
        return ComputeAggregatePreSorted(sorted);
    }

    internal static string ComputeAggregatePreSorted(IReadOnlyList<LayerSelectionSnapshot> sortedLayers)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        Span<byte> buffer = stackalloc byte[StackBufferSize];
        var buffered = 0;

        for (var i = 0; i < sortedLayers.Count; i++)
        {
            var layer = sortedLayers[i];
            AppendUtf8String(hash, buffer, ref buffered, layer.LayerUri);
            AppendByte(hash, buffer, ref buffered, 0);
            AppendUtf8String(hash, buffer, ref buffered, layer.OidDigest);
            AppendByte(hash, buffer, ref buffered, (byte)'\n');
        }

        if (buffered > 0)
        {
            hash.AppendData(buffer[..buffered]);
        }

        return FinalizeHex(hash);
    }

    private static void AppendByte(IncrementalHash hash, Span<byte> buffer, ref int buffered, byte value)
    {
        if (buffered == buffer.Length)
        {
            hash.AppendData(buffer);
            buffered = 0;
        }

        buffer[buffered++] = value;
    }

    private static void AppendUtf8String(IncrementalHash hash, Span<byte> buffer, ref int buffered, string value)
    {
        if (string.IsNullOrEmpty(value))
        {
            return;
        }

        var maxByteCount = Encoding.UTF8.GetMaxByteCount(value.Length);
        if (maxByteCount <= buffer.Length - buffered)
        {
            buffered += Encoding.UTF8.GetBytes(value, buffer[buffered..]);
            return;
        }

        if (buffered > 0)
        {
            hash.AppendData(buffer[..buffered]);
            buffered = 0;
        }

        var exactByteCount = Encoding.UTF8.GetByteCount(value);
        if (exactByteCount <= buffer.Length)
        {
            buffered = Encoding.UTF8.GetBytes(value, buffer);
            return;
        }

        var rented = ArrayPool<byte>.Shared.Rent(exactByteCount);
        try
        {
            var written = Encoding.UTF8.GetBytes(value, rented);
            hash.AppendData(rented.AsSpan(0, written));
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(rented);
        }
    }

    private static string FinalizeHex(IncrementalHash hash)
    {
        Span<byte> digest = stackalloc byte[SHA256.HashSizeInBytes];
        hash.GetHashAndReset(digest);
        return Convert.ToHexString(digest).ToLowerInvariant();
    }
}

internal static class ProjectIdentity
{
    internal static Uri? GetHttpUri(string value) =>
        Uri.TryCreate(value, UriKind.Absolute, out var uri) &&
        (uri.Scheme == Uri.UriSchemeHttp || uri.Scheme == Uri.UriSchemeHttps)
            ? uri
            : null;

    internal static string Canonicalize(string? value)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return string.Empty;
        }

        var trimmed = value.Trim();
        if (GetHttpUri(trimmed) is { } uri)
        {
            if (!string.IsNullOrEmpty(uri.UserInfo))
            {
                throw new ApiException(400, "project_uri_userinfo_forbidden", "Project URI must not contain credentials.");
            }

            var builder = new UriBuilder(uri)
            {
                Query = string.Empty,
                Fragment = string.Empty,
                UserName = string.Empty,
                Password = string.Empty,
            };
            return builder.Uri.AbsoluteUri.TrimEnd('/');
        }

        try
        {
            return Path.GetFullPath(trimmed).TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
        }
        catch (Exception ex) when (ex is ArgumentException or NotSupportedException or PathTooLongException)
        {
            throw new ApiException(400, "invalid_project_uri", "Project URI is not a valid local path or HTTP(S) URI.");
        }
    }

    internal static bool Equals(string left, string right) =>
        string.Equals(left, right, StringComparison.OrdinalIgnoreCase);
}
