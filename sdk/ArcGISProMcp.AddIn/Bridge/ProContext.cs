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

    internal static async Task<ProContextSnapshot> CaptureAsync(ProEventController events)
    {
        for (var attempt = 0; attempt < 2; attempt++)
        {
            var generations = events.Generations;
            var captured = await QueuedTask.Run(() => Capture(generations)).ConfigureAwait(false);
            if (generations == events.Generations)
            {
                return captured;
            }
        }

        throw new ApiException(409, "context_busy", "The active ArcGIS Pro context changed; retry the snapshot.");
    }

    private static ProContextSnapshot Capture(ContextGenerations generations)
    {
        var project = CaptureStep("project", () => Project.Current);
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
                var selection = map.GetSelection().ToDictionary();
                var entries = new List<KeyValuePair<MapMember, List<long>>>(selection.Count);
                foreach (var pair in selection)
                {
                    if (pair.Value.Count > 0)
                    {
                        entries.Add(pair);
                    }
                }

                entries.Sort(static (left, right) => StringComparer.Ordinal.Compare(left.Key.URI, right.Key.URI));
                var result = new List<LayerSelectionSnapshot>(entries.Count);
                foreach (var pair in entries)
                {
                    var ids = pair.Value.ToArray();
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
    private const int MaxFormattedInt64WithNewlineBytes = 21;

    internal static string ComputeLayer(string layerUri, IEnumerable<long> objectIds)
    {
        var sorted = objectIds.ToArray();
        Array.Sort(sorted);
        return ComputeLayerPreSorted(layerUri, sorted);
    }

    internal static string ComputeLayerPreSorted(string layerUri, ReadOnlySpan<long> sortedObjectIds)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        Span<byte> buffer = stackalloc byte[StackBufferSize];
        var offset = 0;

        AppendUtf8(hash, layerUri, buffer, ref offset);
        AppendByte(hash, 0, buffer, ref offset);

        foreach (var objectId in sortedObjectIds)
        {
            if (buffer.Length - offset < MaxFormattedInt64WithNewlineBytes)
            {
                hash.AppendData(buffer[..offset]);
                offset = 0;
            }

            if (!Utf8Formatter.TryFormat(objectId, buffer[offset..], out var written))
            {
                throw new InvalidOperationException("Failed to format object ID.");
            }

            offset += written;
            buffer[offset++] = (byte)'\n';
        }

        if (offset > 0)
        {
            hash.AppendData(buffer[..offset]);
        }

        return FinalizeHexDigest(hash);
    }

    internal static string ComputeAggregate(IEnumerable<LayerSelectionSnapshot> layers)
    {
        var sorted = layers.ToArray();
        Array.Sort(sorted, static (left, right) => StringComparer.Ordinal.Compare(left.LayerUri, right.LayerUri));
        return ComputeAggregatePreSorted(sorted);
    }

    internal static string ComputeAggregatePreSorted(IReadOnlyList<LayerSelectionSnapshot> sortedLayers)
    {
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        Span<byte> buffer = stackalloc byte[StackBufferSize];
        var offset = 0;

        for (var i = 0; i < sortedLayers.Count; i++)
        {
            var layer = sortedLayers[i];
            AppendUtf8(hash, layer.LayerUri, buffer, ref offset);
            AppendByte(hash, 0, buffer, ref offset);
            AppendUtf8(hash, layer.OidDigest, buffer, ref offset);
            AppendByte(hash, (byte)'\n', buffer, ref offset);
        }

        if (offset > 0)
        {
            hash.AppendData(buffer[..offset]);
        }

        return FinalizeHexDigest(hash);
    }

    private static void AppendUtf8(IncrementalHash hash, string value, Span<byte> buffer, ref int offset)
    {
        if (string.IsNullOrEmpty(value))
        {
            return;
        }

        var maxByteCount = Encoding.UTF8.GetMaxByteCount(value.Length);
        if (maxByteCount <= buffer.Length)
        {
            if (offset + maxByteCount > buffer.Length)
            {
                hash.AppendData(buffer[..offset]);
                offset = 0;
            }

            offset += Encoding.UTF8.GetBytes(value.AsSpan(), buffer[offset..]);
            return;
        }

        var byteCount = Encoding.UTF8.GetByteCount(value);
        if (byteCount <= buffer.Length)
        {
            if (offset + byteCount > buffer.Length)
            {
                hash.AppendData(buffer[..offset]);
                offset = 0;
            }

            offset += Encoding.UTF8.GetBytes(value.AsSpan(), buffer[offset..]);
            return;
        }

        if (offset > 0)
        {
            hash.AppendData(buffer[..offset]);
            offset = 0;
        }

        var rented = ArrayPool<byte>.Shared.Rent(byteCount);
        try
        {
            var written = Encoding.UTF8.GetBytes(value.AsSpan(), rented);
            hash.AppendData(rented.AsSpan(0, written));
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(rented);
        }
    }

    private static void AppendByte(IncrementalHash hash, byte value, Span<byte> buffer, ref int offset)
    {
        if (offset == buffer.Length)
        {
            hash.AppendData(buffer);
            offset = 0;
        }

        buffer[offset++] = value;
    }

    private static string FinalizeHexDigest(IncrementalHash hash)
    {
        Span<byte> digest = stackalloc byte[32];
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
