using System.Diagnostics;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using System.Net.Sockets;
using System.Text;
using ArcGIS.Core.Data;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Core.Events;
using ArcGIS.Desktop.Core.Geoprocessing;
using ArcGIS.Desktop.Framework.Threading.Tasks;
using ArcGIS.Desktop.Mapping;
using ArcGIS.Desktop.Mapping.Events;
using ArcGISProMcp.AddIn.Bridge;
using ArcGISProMcp.AddIn.Editing;
using ArcGISProMcp.AddIn.Events;
using ArcGISProMcp.AddIn.Jobs;
using ArcGISProMcp.AddIn.Window;

namespace ArcGISProMcp.AddIn.Tests;

internal static class Program
{
    private static async Task<int> Main(string[] args)
    {
        var filter = args.Length > 0 ? args[0] : null;
        var tests = new (string Name, Func<Task> Run)[]
        {
            ("Concurrency_RefreshDoesNotBlockLeaseRenewAndJobCancel", TestConcurrencyAsync),
            ("Regression_LeaseRenewalDuringDrawWait", TestLeaseRenewalDuringDrawWaitAsync),
            ("Regression_LeaseReleaseDuringDrawWait", TestLeaseReleaseDuringDrawWaitAsync),
            ("Regression_ActiveMapChangeDuringDrawWait", TestActiveMapChangeDuringDrawWaitAsync),
            ("Regression_DrawTimeoutReturnsDrawCompletedFalse", TestDrawTimeoutAsync),
            ("Security_PathPolicyConsistency", TestPathPolicyConsistencyAsync),
            ("Regression_CloudProjectLeaseIdentity", TestCloudProjectLeaseIdentityAsync),
            ("Perf_QueuedTaskHopCountsForReadsMutationsAndEdits", TestQueuedTaskHopCountsAsync),
            ("Regression_LeaseValidationErrorCodesAndProjectChanged", TestLeaseValidationErrorCodesAndProjectChangedAsync),
            ("Regression_EditCommandLeaseInvalidationMidOperation", TestEditCommandLeaseInvalidationMidOperationAsync),
            ("Parity_OidSelectionDigestBufferedAndPreSorted", TestOidSelectionDigestParityAsync),
            ("Parity_OrdinalFieldIndexExactMissingCaseAndDuplicate", TestOrdinalFieldIndexParityAsync),
            ("Regression_FeatureEditOrdinalSchemaLookupParity", TestFeatureEditOrdinalSchemaLookupParityAsync),
            ("Integration_KeepAliveReusesGetSocketAndClosesPost", TestKeepAliveGetReuseAndPostCloseAsync),
        };

        var passed = 0;
        var failed = 0;
        foreach (var (name, run) in tests)
        {
            if (filter is not null && !name.Contains(filter, StringComparison.OrdinalIgnoreCase))
            {
                continue;
            }

            try
            {
                Console.WriteLine($"[RUN]  {name}");
                await run().ConfigureAwait(false);
                Console.WriteLine($"[PASS] {name}");
                passed++;
            }
            catch (Exception ex)
            {
                Console.Error.WriteLine($"[FAIL] {name}: {ex.Message}");
                failed++;
            }
        }

        Console.WriteLine($"Summary: {passed} passed, {failed} failed.");
        return failed == 0 ? 0 : 1;
    }

    private static async Task TestConcurrencyAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);

        // Start a long-running GP job so POST /v1/jobs/{jobId}/cancel exercises the real cancel path.
        var jobRelease = new TaskCompletionSource<IGPResult>(TaskCreationOptions.RunContinuationsAsynchronously);
        Geoprocessing.ExecuteToolHandler = async (_, _, _, ct, _, _) =>
        {
            using var reg = ct.Register(() => jobRelease.TrySetResult(new FakeGPResult { IsCanceled = true }));
            return await jobRelease.Task.ConfigureAwait(false);
        };

        var startJobResponse = await harness.PostAsync(
            "/v1/jobs",
            new
            {
                toolName = "management.CopyFeatures",
                parameters = new[] { harness.InputFilePath, harness.OutputFilePath },
                confirm = true,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, startJobResponse.StatusCode, $"start job failed: {startJobResponse.Body}");
        var jobId = startJobResponse.Json.GetProperty("job").GetProperty("jobId").GetString()!;

        var redrawTriggered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var activeView = MapView.Active!;
        activeView.OnRedraw = clearCache =>
        {
            redrawTriggered.TrySetResult(true);
            _ = Task.Run(async () =>
            {
                await Task.Delay(3000).ConfigureAwait(false);
                DrawCompleteEvent.Publish(new MapViewEventArgs { MapView = activeView });
            });
        };

        var contextGeneration = harness.Events.ContextGeneration;
        var refreshWatch = Stopwatch.StartNew();
        var refreshTask = harness.PostAsync(
            "/v1/view/refresh",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedContextGeneration = contextGeneration,
                clearCache = false,
                waitMilliseconds = 5000,
            },
            lease);

        await redrawTriggered.Task.WaitAsync(TimeSpan.FromSeconds(5)).ConfigureAwait(false);
        await Task.Delay(100).ConfigureAwait(false);

        var renewWatch = Stopwatch.StartNew();
        var renewTask = harness.PostAsync("/v1/lease/renew", null, lease);

        var cancelWatch = Stopwatch.StartNew();
        var cancelTask = harness.PostAsync(
            $"/v1/jobs/{jobId}/cancel",
            new { confirm = true },
            lease);

        var renewResponse = await renewTask.ConfigureAwait(false);
        renewWatch.Stop();

        var cancelResponse = await cancelTask.ConfigureAwait(false);
        cancelWatch.Stop();

        var refreshResponse = await refreshTask.ConfigureAwait(false);
        refreshWatch.Stop();

        Console.WriteLine(
            $"  Measurements: renew=HTTP {renewResponse.StatusCode} ({renewWatch.ElapsedMilliseconds} ms, error={renewResponse.ErrorCode}), " +
            $"cancel=HTTP {cancelResponse.StatusCode} ({cancelWatch.ElapsedMilliseconds} ms, error={cancelResponse.ErrorCode}), " +
            $"refresh=HTTP {refreshResponse.StatusCode} ({refreshWatch.ElapsedMilliseconds} ms, drawCompleted={TryGetBool(refreshResponse.Json, "view", "drawCompleted")})");

        AssertEqual(200, renewResponse.StatusCode, $"Expected lease/renew HTTP 200, got {renewResponse.StatusCode}: {renewResponse.Body}");
        AssertEqual(200, cancelResponse.StatusCode, $"Expected jobs/cancel HTTP 200, got {cancelResponse.StatusCode}: {cancelResponse.Body}");
        AssertTrue(renewWatch.ElapsedMilliseconds < 500, $"Expected lease/renew < 500 ms, took {renewWatch.ElapsedMilliseconds} ms");
        AssertTrue(cancelWatch.ElapsedMilliseconds < 500, $"Expected jobs/cancel < 500 ms, took {cancelWatch.ElapsedMilliseconds} ms");

        AssertEqual(200, refreshResponse.StatusCode, $"Expected view/refresh HTTP 200, got {refreshResponse.StatusCode}: {refreshResponse.Body}");
        AssertEqual(true, TryGetBool(refreshResponse.Json, "view", "drawCompleted"), "Expected drawCompleted=true");
        AssertTrue(refreshWatch.ElapsedMilliseconds >= 2800, $"Expected refresh to wait for draw signal (~3000 ms), took {refreshWatch.ElapsedMilliseconds} ms");
    }

    private static async Task TestLeaseRenewalDuringDrawWaitAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        var activeView = MapView.Active!;
        var redrawTriggered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        activeView.OnRedraw = _ => redrawTriggered.TrySetResult(true);

        var refreshTask = harness.PostAsync(
            "/v1/view/refresh",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedContextGeneration = harness.Events.ContextGeneration,
                clearCache = true,
                waitMilliseconds = 5000,
            },
            lease);

        await redrawTriggered.Task.WaitAsync(TimeSpan.FromSeconds(5)).ConfigureAwait(false);

        var renewResponse = await harness.PostAsync("/v1/lease/renew", null, lease).ConfigureAwait(false);
        AssertEqual(200, renewResponse.StatusCode, $"renew failed: {renewResponse.Body}");

        DrawCompleteEvent.Publish(new MapViewEventArgs { MapView = activeView });
        var refreshResponse = await refreshTask.ConfigureAwait(false);

        AssertEqual(200, refreshResponse.StatusCode, $"refresh failed after renewal: {refreshResponse.Body}");
        AssertEqual(true, TryGetBool(refreshResponse.Json, "view", "drawCompleted"), "Expected drawCompleted=true");
    }

    private static async Task TestLeaseReleaseDuringDrawWaitAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        var activeView = MapView.Active!;
        var redrawTriggered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        activeView.OnRedraw = _ => redrawTriggered.TrySetResult(true);

        var refreshTask = harness.PostAsync(
            "/v1/view/refresh",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedContextGeneration = harness.Events.ContextGeneration,
                clearCache = false,
                waitMilliseconds = 5000,
            },
            lease);

        await redrawTriggered.Task.WaitAsync(TimeSpan.FromSeconds(5)).ConfigureAwait(false);

        var releaseResponse = await harness.PostAsync("/v1/lease/release", null, lease).ConfigureAwait(false);
        AssertEqual(200, releaseResponse.StatusCode, $"release failed: {releaseResponse.Body}");

        DrawCompleteEvent.Publish(new MapViewEventArgs { MapView = activeView });
        var refreshResponse = await refreshTask.ConfigureAwait(false);

        AssertEqual(409, refreshResponse.StatusCode, $"Expected 409 after lease release, got {refreshResponse.StatusCode}: {refreshResponse.Body}");
        AssertEqual("mutation_context_changed", refreshResponse.ErrorCode, $"Expected mutation_context_changed, got {refreshResponse.Body}");
    }

    private static async Task TestActiveMapChangeDuringDrawWaitAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        var originalView = MapView.Active!;
        var redrawTriggered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        originalView.OnRedraw = _ => redrawTriggered.TrySetResult(true);

        var refreshTask = harness.PostAsync(
            "/v1/view/refresh",
            new
            {
                confirm = true,
                expectedMapUri = originalView.Map.URI,
                expectedContextGeneration = harness.Events.ContextGeneration,
                clearCache = false,
                waitMilliseconds = 5000,
            },
            lease);

        await redrawTriggered.Task.WaitAsync(TimeSpan.FromSeconds(5)).ConfigureAwait(false);

        // Switch the active map while WaitForDrawAsync is in flight.
        MapView.Active = new MapView
        {
            Map = new Map { URI = "CIMPATH=other_map.xml", Name = "OtherMap" },
        };
        DrawCompleteEvent.Publish(new MapViewEventArgs { MapView = originalView });

        var refreshResponse = await refreshTask.ConfigureAwait(false);
        AssertEqual(409, refreshResponse.StatusCode, $"Expected 409 after map switch, got {refreshResponse.StatusCode}: {refreshResponse.Body}");
        AssertEqual("mutation_context_changed", refreshResponse.ErrorCode, $"Expected mutation_context_changed, got {refreshResponse.Body}");
    }

    private static async Task TestDrawTimeoutAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        var activeView = MapView.Active!;
        activeView.OnRedraw = _ => { /* intentionally never emit DrawCompleteEvent */ };

        var refreshResponse = await harness.PostAsync(
            "/v1/view/refresh",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedContextGeneration = harness.Events.ContextGeneration,
                clearCache = false,
                waitMilliseconds = 200,
            },
            lease).ConfigureAwait(false);

        AssertEqual(200, refreshResponse.StatusCode, $"Expected HTTP 200 on draw timeout, got {refreshResponse.StatusCode}: {refreshResponse.Body}");
        AssertEqual(true, TryGetBool(refreshResponse.Json, "view", "completed"), "Expected completed=true");
        AssertEqual(false, TryGetBool(refreshResponse.Json, "view", "drawCompleted"), "Expected drawCompleted=false");
    }

    private static Task TestPathPolicyConsistencyAsync()
    {
        var tempRoot = Path.Combine(Path.GetTempPath(), "arcgis-mcp-path-policy-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(tempRoot);
        try
        {
            var roots = PathPolicy.ParseRoots(tempRoot, "ARCGIS_PRO_MCP_INPUT_ROOTS");
            var validInput = Path.Combine(tempRoot, "data.gdb", "roads");
            var normalized = PathPolicy.ValidateInput(validInput, roots, "in_features");
            AssertTrue(normalized.StartsWith(roots[0], StringComparison.OrdinalIgnoreCase), "Valid input should normalize under root.");

            var validProject = Path.Combine(tempRoot, "demo.aprx");
            PathPolicy.ValidateProject(validProject, Array.Empty<string>());
            PathPolicy.ValidateProject(validProject, roots);

            var invalidInputs = new[]
            {
                validInput + ";other",
                validInput + "\nnewline",
                "//?/C:/temp/file.shp",
                "\\\\?\\C:\\temp\\file.shp",
                "\\\\.\\pipe\\test",
                "\\??\\C:\\temp\\file.shp",
                validInput + ":stream",
                Path.Combine(tempRoot, "trailing ", "roads"),
                Path.Combine(tempRoot, "trailing."),
            };

            foreach (var bad in invalidInputs)
            {
                var threw = false;
                try
                {
                    PathPolicy.ValidateInput(bad, roots, "in_features");
                }
                catch (ApiException ex)
                {
                    threw = ex.StatusCode == 400;
                }

                AssertTrue(threw, $"Expected 400 ApiException for invalid input: {bad}");
            }

            var uncThrew = false;
            try
            {
                PathPolicy.ValidateProject("\\\\unconfigured.invalid\\share\\demo.aprx", Array.Empty<string>());
            }
            catch (ApiException ex)
            {
                uncThrew = ex.StatusCode == 403 && ex.Code == "unc_path_forbidden";
            }

            AssertTrue(uncThrew, "Expected ApiException for unconfigured UNC project path.");
        }
        finally
        {
            if (Directory.Exists(tempRoot))
            {
                Directory.Delete(tempRoot, recursive: true);
            }
        }

        return Task.CompletedTask;
    }

    private static async Task TestCloudProjectLeaseIdentityAsync()
    {
        const string serverSessionId = "cloud-project-session";
        const string projectUri = "https://portal.example.invalid/projects/sample";
        var previousProject = Project.Current;
        try
        {
            Project.Current = new Project { URI = projectUri + "?view=map", Name = "Example" };
            var request = new AcquireLeaseRequest
            {
                ServerSessionId = serverSessionId,
                ExpectedProjectUri = projectUri + "#overview",
            };
            var ttl = TimeSpan.FromSeconds(45);
            var leases = new ProjectLeaseManager(serverSessionId, ttl, Array.Empty<string>());
            var lease = await leases.AcquireAsync(request).ConfigureAwait(false);
            AssertEqual(projectUri, lease.ProjectUri, "Cloud project should be matched by its canonical identity.");

            var rootedLeases = new ProjectLeaseManager(serverSessionId, ttl, new[] { Path.GetTempPath() });
            var rejected = false;
            try
            {
                await rootedLeases.AcquireAsync(request).ConfigureAwait(false);
            }
            catch (ApiException ex)
            {
                rejected = ex.StatusCode == 400 && ex.Code == "absolute_path_required";
            }

            AssertTrue(rejected, "A configured filesystem root still requires a filesystem project.");
        }
        finally
        {
            Project.Current = previousProject;
        }
    }

    private static async Task TestQueuedTaskHopCountsAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var project = Project.Current!;
        var activeView = MapView.Active!;
        activeView.Map.OperationManager.CanUndo = true;
        activeView.Map.OperationManager.CanRedo = true;

        QueuedTask.ResetRunCount();
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        var acquireHops = QueuedTask.RunCount;
        AssertEqual(1, acquireHops, "POST /v1/lease/acquire should run 1 QueuedTask hop.");

        QueuedTask.ResetRunCount();
        var renewResponse = await harness.PostAsync("/v1/lease/renew", null, lease).ConfigureAwait(false);
        AssertEqual(200, renewResponse.StatusCode, $"lease renew failed: {renewResponse.Body}");
        var renewHops = QueuedTask.RunCount;
        AssertEqual(1, renewHops, "POST /v1/lease/renew should run 1 QueuedTask hop.");

        QueuedTask.ResetRunCount();
        var eventsResponse = await harness.GetAsync("/v1/events", lease).ConfigureAwait(false);
        AssertEqual(200, eventsResponse.StatusCode, $"events failed: {eventsResponse.Body}");
        var eventsHops = QueuedTask.RunCount;
        AssertEqual(1, eventsHops, "GET /v1/events should validate the project URI before returning events.");

        QueuedTask.ResetRunCount();
        var contextResponse = await harness.GetAsync("/v1/context", lease).ConfigureAwait(false);
        AssertEqual(200, contextResponse.StatusCode, $"context failed: {contextResponse.Body}");
        var contextHops = QueuedTask.RunCount;
        AssertEqual(1, contextHops, "GET /v1/context should coalesce URI verification and context capture into 1 hop.");

        QueuedTask.ResetRunCount();
        var editStatusResponse = await harness.GetAsync("/v1/edit/status", lease).ConfigureAwait(false);
        AssertEqual(200, editStatusResponse.StatusCode, $"edit status failed: {editStatusResponse.Body}");
        var editStatusHops = QueuedTask.RunCount;
        AssertEqual(1, editStatusHops, "GET /v1/edit/status should coalesce URI verification and status read into 1 hop.");

        var jobRelease = new TaskCompletionSource<IGPResult>(TaskCreationOptions.RunContinuationsAsynchronously);
        Geoprocessing.ExecuteToolHandler = async (_, _, _, ct, _, _) =>
        {
            using var reg = ct.Register(() => jobRelease.TrySetResult(new FakeGPResult { IsCanceled = true }));
            return await jobRelease.Task.ConfigureAwait(false);
        };

        QueuedTask.ResetRunCount();
        var startJobResponse = await harness.PostAsync(
            "/v1/jobs",
            new
            {
                toolName = "management.CopyFeatures",
                parameters = new[] { harness.InputFilePath, harness.OutputFilePath },
                confirm = true,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, startJobResponse.StatusCode, $"start job failed: {startJobResponse.Body}");
        var startJobHops = QueuedTask.RunCount;
        AssertEqual(1, startJobHops, "POST /v1/jobs should validate the URI once inside the mutation gate.");
        var jobId = startJobResponse.Json.GetProperty("job").GetProperty("jobId").GetString()!;

        QueuedTask.ResetRunCount();
        var getJobResponse = await harness.GetAsync($"/v1/jobs/{jobId}", lease).ConfigureAwait(false);
        AssertEqual(200, getJobResponse.StatusCode, $"get job failed: {getJobResponse.Body}");
        var getJobHops = QueuedTask.RunCount;
        AssertEqual(1, getJobHops, "GET /v1/jobs/{id} should validate the project URI before returning job status.");

        QueuedTask.ResetRunCount();
        var cancelJobResponse = await harness.PostAsync($"/v1/jobs/{jobId}/cancel", new { confirm = true }, lease)
            .ConfigureAwait(false);
        AssertEqual(200, cancelJobResponse.StatusCode, $"cancel job failed: {cancelJobResponse.Body}");
        var cancelJobHops = QueuedTask.RunCount;
        AssertEqual(1, cancelJobHops, "Job cancellation should validate the URI once inside the mutation gate.");

        // Wait briefly for the canceled GP job to exit so HasRunningJob is false before edit commands.
        for (var attempt = 0; attempt < 50; attempt++)
        {
            var poll = await harness.GetAsync($"/v1/jobs/{jobId}", lease).ConfigureAwait(false);
            var status = poll.Json.GetProperty("job").GetProperty("status").GetString();
            if (status is "canceled" or "canceledBeforeStart" or "succeeded" or "failed")
            {
                break;
            }

            await Task.Delay(20).ConfigureAwait(false);
        }

        // Coalesced operation-manager lookup + URI check (1 hop) and response status read (1 hop).
        var genBeforeUndo = harness.Events.EditGeneration;
        QueuedTask.ResetRunCount();
        var undoResponse = await harness.PostAsync(
            "/v1/edit/undo",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedEditGeneration = genBeforeUndo,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, undoResponse.StatusCode, $"undo failed: {undoResponse.Body}");
        var undoHops = QueuedTask.RunCount;
        AssertEqual(2, undoHops, "POST /v1/edit/undo should run 2 QueuedTask hops.");
        AssertEqual(genBeforeUndo + 1, undoResponse.Json.GetProperty("edit").GetProperty("editGeneration").GetInt64(),
            "POST /v1/edit/undo should return incremented editGeneration.");

        var genBeforeRedo = harness.Events.EditGeneration;
        QueuedTask.ResetRunCount();
        var redoResponse = await harness.PostAsync(
            "/v1/edit/redo",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedEditGeneration = genBeforeRedo,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, redoResponse.StatusCode, $"redo failed: {redoResponse.Body}");
        var redoHops = QueuedTask.RunCount;
        AssertEqual(2, redoHops, "POST /v1/edit/redo should run 2 QueuedTask hops.");
        AssertEqual(genBeforeRedo + 1, redoResponse.Json.GetProperty("edit").GetProperty("editGeneration").GetInt64(),
            "POST /v1/edit/redo should return incremented editGeneration.");

        // One in-gate lease check and one response status read.
        project.HasEdits = true;
        var genBeforeSave = harness.Events.EditGeneration;
        QueuedTask.ResetRunCount();
        var saveResponse = await harness.PostAsync(
            "/v1/edit/save",
            new
            {
                confirm = true,
                expectedEditGeneration = genBeforeSave,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, saveResponse.StatusCode, $"save failed: {saveResponse.Body}");
        var saveHops = QueuedTask.RunCount;
        AssertEqual(2, saveHops, "POST /v1/edit/save should run 2 QueuedTask hops.");
        AssertEqual(genBeforeSave + 1, saveResponse.Json.GetProperty("edit").GetProperty("editGeneration").GetInt64(),
            "POST /v1/edit/save should return incremented editGeneration.");
        AssertEqual(false, saveResponse.Json.GetProperty("edit").GetProperty("hasEdits").GetBoolean(),
            "POST /v1/edit/save should report the cleared edit status.");

        project.HasEdits = true;
        var genBeforeDiscard = harness.Events.EditGeneration;
        QueuedTask.ResetRunCount();
        var discardResponse = await harness.PostAsync(
            "/v1/edit/discard",
            new
            {
                confirm = true,
                confirmDiscardAll = true,
                expectedEditGeneration = genBeforeDiscard,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, discardResponse.StatusCode, $"discard failed: {discardResponse.Body}");
        var discardHops = QueuedTask.RunCount;
        AssertEqual(2, discardHops, "POST /v1/edit/discard should run 2 QueuedTask hops.");
        AssertEqual(genBeforeDiscard + 1, discardResponse.Json.GetProperty("edit").GetProperty("editGeneration").GetInt64(),
            "POST /v1/edit/discard should return incremented editGeneration.");
        AssertEqual(false, discardResponse.Json.GetProperty("edit").GetProperty("hasEdits").GetBoolean(),
            "POST /v1/edit/discard should report the cleared edit status.");

        // Coalesced view mutation: camera update + URI confirmation + ProContext capture in 1 hop.
        QueuedTask.ResetRunCount();
        var cameraResponse = await harness.PostAsync(
            "/v1/view/camera",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedContextGeneration = harness.Events.ContextGeneration,
                expectedSpatialReferenceWkid = activeView.Camera.SpatialReference!.Wkid,
                scale = 5000.0,
                durationMilliseconds = 0,
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, cameraResponse.StatusCode, $"camera failed: {cameraResponse.Body}");
        var cameraHops = QueuedTask.RunCount;
        AssertEqual(1, cameraHops, "POST /v1/view/camera should coalesce URI check, mutation, and context capture into 1 hop.");

        // Coalesced feature edit: modify + URI confirmation + ProContext capture in 1 hop.
        var editLayer = new FeatureLayer
        {
            URI = "CIMPATH=map/hop_parcels.xml",
            Name = "HopParcels",
            SchemaAttributes = new List<ArcGIS.Desktop.Editing.Attributes.Attribute>
            {
                new() { FieldName = "NAME", FieldType = FieldType.String, IsEditable = true, IsNullable = true },
            },
        };
        activeView.Map.Layers = new List<Layer> { editLayer };
        activeView.Map.Selection = new Dictionary<MapMember, List<long>> { [editLayer] = new() { 1L, 2L } };
        var editDigest = OidSelectionDigest.ComputeLayer(editLayer.URI, new[] { 1L, 2L });
        QueuedTask.ResetRunCount();
        var modifyResponse = await harness.PostAsync(
            "/v1/features/modify",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                layerUri = editLayer.URI,
                expectedContextGeneration = harness.Events.ContextGeneration,
                expectedEditGeneration = harness.Events.EditGeneration,
                expectedSelectionGeneration = harness.Events.SelectionGeneration,
                expectedCount = 2,
                expectedOidDigest = editDigest,
                attributes = new Dictionary<string, string> { ["NAME"] = "Coalesced" },
            },
            lease).ConfigureAwait(false);
        AssertEqual(200, modifyResponse.StatusCode, $"feature modify failed: {modifyResponse.Body}");
        var modifyHops = QueuedTask.RunCount;
        AssertEqual(1, modifyHops, "POST /v1/features/modify should coalesce URI check, edit, and context capture into 1 hop.");

        Console.WriteLine(
            $"  Hop counts: acquire={acquireHops}, renew={renewHops}, events={eventsHops}, context={contextHops}, " +
            $"editStatus={editStatusHops}, startJob={startJobHops}, getJob={getJobHops}, cancelJob={cancelJobHops}, " +
            $"undo={undoHops}, redo={redoHops}, save={saveHops}, discard={discardHops}, camera={cameraHops}, modify={modifyHops}");
    }

    private static async Task TestLeaseValidationErrorCodesAndProjectChangedAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);

        // 1. invalid_lease without MCT hop
        QueuedTask.ResetRunCount();
        var invalidLeaseResponse = await harness.GetAsync("/v1/events", "bogus-lease-id").ConfigureAwait(false);
        AssertEqual(409, invalidLeaseResponse.StatusCode, $"Expected 409 for invalid lease: {invalidLeaseResponse.Body}");
        AssertEqual("invalid_lease", invalidLeaseResponse.ErrorCode, $"Expected invalid_lease: {invalidLeaseResponse.Body}");
        AssertEqual(0, QueuedTask.RunCount, "invalid_lease rejection should run 0 QueuedTask hops.");

        // 2. lease_expired without MCT hop (using a short-lived ProjectLeaseManager)
        var expiringLeases = new ProjectLeaseManager("exp-session", TimeSpan.FromMilliseconds(1), Array.Empty<string>());
        var expLease = await expiringLeases.AcquireAsync(new AcquireLeaseRequest
        {
            ServerSessionId = "exp-session",
            ExpectedProjectUri = harness.ProjectPath,
            TtlSeconds = 10,
        }).ConfigureAwait(false);
        // Renew with 1 ms default TTL so it expires immediately.
        await expiringLeases.ValidateAsync("exp-session", expLease.LeaseId, renew: true).ConfigureAwait(false);
        await Task.Delay(25).ConfigureAwait(false);
        QueuedTask.ResetRunCount();
        string? expiredCode = null;
        try
        {
            await expiringLeases.ValidateAsync("exp-session", expLease.LeaseId, renew: false).ConfigureAwait(false);
        }
        catch (ApiException ex)
        {
            AssertEqual(409, ex.StatusCode, "lease_expired should return 409.");
            expiredCode = ex.Code;
        }
        AssertEqual("lease_expired", expiredCode, "Expected lease_expired error code.");
        AssertEqual(0, QueuedTask.RunCount, "lease_expired rejection (renew=false) should run 0 QueuedTask hops.");

        // 3. The URI can change before an invalidation event is observed.
        var project = Project.Current!;
        var originalUri = project.URI;
        var differentUri = Path.Combine(Path.GetDirectoryName(originalUri)!, "Different.aprx");
        project.URI = differentUri;
        var contextMismatch = await harness.GetAsync("/v1/context", lease).ConfigureAwait(false);
        AssertEqual(409, contextMismatch.StatusCode, $"Expected 409 on project_changed: {contextMismatch.Body}");
        AssertEqual("project_changed", contextMismatch.ErrorCode, "A normal read must reject a stale project lease.");

        foreach (var path in new[] { "/v1/events", $"/v1/jobs/{Guid.NewGuid():N}" })
        {
            project.URI = originalUri;
            var staleLease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
            project.URI = differentUri;
            var result = await harness.GetAsync(path, staleLease).ConfigureAwait(false);
            AssertEqual(409, result.StatusCode, $"Expected 409 for {path}: {result.Body}");
            AssertEqual("project_changed", result.ErrorCode, $"{path} must reject a stale project lease.");
        }

        project.HasEdits = true;
        var attemptedWrites = 0;
        Task<bool> CountEdit()
        {
            attemptedWrites++;
            return Task.FromResult(true);
        }
        project.OnSaveEdits = CountEdit;
        project.OnDiscardEdits = CountEdit;
        foreach (var path in new[] { "/v1/edit/save", "/v1/edit/discard" })
        {
            project.URI = originalUri;
            var staleLease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
            project.URI = differentUri;
            var result = await harness.PostAsync(path, new
            {
                confirm = true,
                confirmDiscardAll = true,
                expectedEditGeneration = harness.Events.EditGeneration,
            }, staleLease).ConfigureAwait(false);
            AssertEqual(409, result.StatusCode, $"Expected 409 for {path}: {result.Body}");
            AssertEqual("project_changed", result.ErrorCode, $"{path} must reject a stale project lease.");
        }
        AssertEqual(0, attemptedWrites, "No edit command may run under a stale project lease.");
        project.OnSaveEdits = null;
        project.OnDiscardEdits = null;

        project.URI = originalUri;
        var renewLease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        project.URI = differentUri;
        QueuedTask.ResetRunCount();
        var renewMismatch = await harness.PostAsync("/v1/lease/renew", null, renewLease).ConfigureAwait(false);
        AssertEqual(409, renewMismatch.StatusCode, $"Expected 409 on project_changed: {renewMismatch.Body}");
        AssertEqual("project_changed", renewMismatch.ErrorCode, $"Expected project_changed: {renewMismatch.Body}");
        AssertEqual(1, QueuedTask.RunCount, "POST /v1/lease/renew should run 1 QueuedTask hop to verify project URI.");

        // Restore URI and acquire a fresh lease to test OnProjectChanged invalidation.
        project.URI = originalUri;
        var freshLease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        ProjectClosedEvent.Publish(new ProjectEventArgs());

        QueuedTask.ResetRunCount();
        var afterCloseResponse = await harness.GetAsync("/v1/events", freshLease).ConfigureAwait(false);
        AssertEqual(409, afterCloseResponse.StatusCode, $"Expected 409 after ProjectClosedEvent: {afterCloseResponse.Body}");
        AssertEqual("invalid_lease", afterCloseResponse.ErrorCode, $"Expected invalid_lease after ProjectClosedEvent: {afterCloseResponse.Body}");
        AssertEqual(0, QueuedTask.RunCount, "Post-invalidation read should run 0 QueuedTask hops.");
    }

    private static async Task TestEditCommandLeaseInvalidationMidOperationAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var lease = await harness.AcquireLeaseAsync().ConfigureAwait(false);
        var activeView = MapView.Active!;
        activeView.Map.OperationManager.CanUndo = true;
        activeView.Map.OperationManager.OnUndo = () =>
        {
            // Simulate project change firing while the edit command executes.
            ProjectClosedEvent.Publish(new ProjectEventArgs());
            return Task.CompletedTask;
        };

        var genBefore = harness.Events.EditGeneration;
        QueuedTask.ResetRunCount();
        var response = await harness.PostAsync(
            "/v1/edit/undo",
            new
            {
                confirm = true,
                expectedMapUri = activeView.Map.URI,
                expectedEditGeneration = genBefore,
            },
            lease).ConfigureAwait(false);

        AssertEqual(409, response.StatusCode, $"Expected 409 mutation_context_changed: {response.Body}");
        AssertEqual("mutation_context_changed", response.ErrorCode, $"Expected mutation_context_changed: {response.Body}");
        // Single coalesced operation-manager lookup + URI check, without a final status read.
        AssertEqual(1, QueuedTask.RunCount, "Mid-command invalidation should reject before GetStatusAsync.");
        // EditGeneration incremented once by ProjectClosedEvent, NOT a second time by MarkEditContextChanged.
        AssertEqual(genBefore + 1, harness.Events.EditGeneration,
            "Mid-command invalidation should reject before MarkEditContextChanged.");
    }

    private static async Task TestOidSelectionDigestParityAsync()
    {
        static string ReferenceLayerDigest(string layerUri, IEnumerable<long> objectIds)
        {
            using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            hash.AppendData(Encoding.UTF8.GetBytes(layerUri));
            hash.AppendData(new byte[] { 0 });
            foreach (var oid in objectIds.OrderBy(value => value))
            {
                hash.AppendData(Encoding.UTF8.GetBytes(oid.ToString(System.Globalization.CultureInfo.InvariantCulture)));
                hash.AppendData(new byte[] { (byte)'\n' });
            }

            return Convert.ToHexString(hash.GetHashAndReset()).ToLowerInvariant();
        }

        static string ReferenceAggregateDigest(IEnumerable<LayerSelectionSnapshot> layers)
        {
            using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
            foreach (var layer in layers.OrderBy(item => item.LayerUri, StringComparer.Ordinal))
            {
                hash.AppendData(Encoding.UTF8.GetBytes(layer.LayerUri));
                hash.AppendData(new byte[] { 0 });
                hash.AppendData(Encoding.UTF8.GetBytes(layer.OidDigest));
                hash.AppendData(new byte[] { (byte)'\n' });
            }

            return Convert.ToHexString(hash.GetHashAndReset()).ToLowerInvariant();
        }

        var longUri = "CIMPATH=map/" + new string('a', 5000) + "_图层.xml";
        var cases = new (string Name, string Uri, long[] Oids)[]
        {
            ("empty", "CIMPATH=map/empty.xml", Array.Empty<long>()),
            ("single", "CIMPATH=map/single.xml", new[] { 42L }),
            ("negative_and_extremes", "CIMPATH=map/extremes.xml", new[] { long.MaxValue, -1L, 0L, long.MinValue, 1234567890123L }),
            ("unsorted_medium", "CIMPATH=map/unsorted.xml", new[] { 99L, 3L, 42L, 1L, 500L, 17L }),
            ("long_uri_over_4096_bytes", longUri, new[] { 10L, 2L, 30L }),
            ("empty_uri", string.Empty, new[] { 1L, 2L }),
        };

        foreach (var (name, uri, oids) in cases)
        {
            var expected = ReferenceLayerDigest(uri, oids);
            var snapshotBefore = (long[])oids.Clone();
            var actualUnsorted = OidSelectionDigest.ComputeLayer(uri, oids);
            AssertEqual(expected, actualUnsorted, $"ComputeLayer mismatch for {name}");
            // Verify ComputeLayer did not mutate caller's array
            for (var i = 0; i < oids.Length; i++)
            {
                AssertEqual(snapshotBefore[i], oids[i], $"ComputeLayer mutated caller array for {name} at index {i}");
            }

            var sorted = (long[])oids.Clone();
            Array.Sort(sorted);
            var actualPreSorted = OidSelectionDigest.ComputeLayerPreSorted(uri, sorted);
            AssertEqual(expected, actualPreSorted, $"ComputeLayerPreSorted mismatch for {name}");
        }

        // 100,000-OID parity check
        var largeOids = new long[100_000];
        for (var i = 0; i < largeOids.Length; i++)
        {
            largeOids[i] = 100_000 - i;
        }

        var expectedLarge = ReferenceLayerDigest("CIMPATH=map/large.xml", largeOids);
        AssertEqual(expectedLarge, OidSelectionDigest.ComputeLayer("CIMPATH=map/large.xml", largeOids),
            "ComputeLayer mismatch for 100k OIDs");
        Array.Sort(largeOids);
        AssertEqual(expectedLarge, OidSelectionDigest.ComputeLayerPreSorted("CIMPATH=map/large.xml", largeOids),
            "ComputeLayerPreSorted mismatch for 100k OIDs");

        // Multi-layer aggregate parity (including unsorted input and >4096-byte URI)
        var snapshots = new List<LayerSelectionSnapshot>
        {
            new("CIMPATH=map/z_layer.xml", "Z", 2, OidSelectionDigest.ComputeLayer("CIMPATH=map/z_layer.xml", new[] { 1L, 2L })),
            new(longUri, "Long", 3, OidSelectionDigest.ComputeLayer(longUri, new[] { 10L, 2L, 30L })),
            new("CIMPATH=map/a_layer.xml", "A", 1, OidSelectionDigest.ComputeLayer("CIMPATH=map/a_layer.xml", new[] { 7L })),
        };
        var expectedAgg = ReferenceAggregateDigest(snapshots);
        AssertEqual(expectedAgg, OidSelectionDigest.ComputeAggregate(snapshots), "ComputeAggregate mismatch");
        var sortedSnapshots = snapshots.OrderBy(item => item.LayerUri, StringComparer.Ordinal).ToList();
        AssertEqual(expectedAgg, OidSelectionDigest.ComputeAggregatePreSorted(sortedSnapshots),
            "ComputeAggregatePreSorted mismatch");
        AssertEqual(ReferenceAggregateDigest(Array.Empty<LayerSelectionSnapshot>()),
            OidSelectionDigest.ComputeAggregatePreSorted(Array.Empty<LayerSelectionSnapshot>()),
            "ComputeAggregatePreSorted empty mismatch");

        // End-to-end ProContext.CaptureAsync parity with unsorted multi-layer selection and an empty layer.
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var layerZ = new FeatureLayer { URI = "CIMPATH=map/z_layer.xml", Name = "Z" };
        var layerA = new FeatureLayer { URI = "CIMPATH=map/a_layer.xml", Name = "A" };
        var layerEmpty = new FeatureLayer { URI = "CIMPATH=map/empty_layer.xml", Name = "Empty" };
        MapView.Active!.Map.Selection = new Dictionary<MapMember, List<long>>
        {
            [layerZ] = new() { 9, 4 },
            [layerEmpty] = new(),
            [layerA] = new() { 100, 10 },
        };

        var snapshot = await ProContext.CaptureAsync(harness.Events).ConfigureAwait(false);
        AssertEqual(4, snapshot.Selection.TotalCount, "ProContext.Capture totalCount mismatch.");
        AssertEqual(2, snapshot.Selection.Layers.Count, "ProContext.Capture should exclude empty selection layers.");
        AssertEqual("CIMPATH=map/a_layer.xml", snapshot.Selection.Layers[0].LayerUri, "Selection layers should be ordinal-sorted.");
        AssertEqual("CIMPATH=map/z_layer.xml", snapshot.Selection.Layers[1].LayerUri, "Selection layers should be ordinal-sorted.");
        AssertEqual(
            ReferenceLayerDigest("CIMPATH=map/a_layer.xml", new[] { 100L, 10L }),
            snapshot.Selection.Layers[0].OidDigest,
            "ProContext.Capture layer A digest mismatch.");
        AssertEqual(
            ReferenceAggregateDigest(snapshot.Selection.Layers),
            snapshot.Selection.OidDigest,
            "ProContext.Capture aggregate digest mismatch.");
    }

    private sealed record FakeSchemaField(string? FieldName, string Tag);

    private static Task TestOrdinalFieldIndexParityAsync()
    {
        var fields = new[]
        {
            new FakeSchemaField("NAME", "upper"),
            new FakeSchemaField("name", "lower"),
            new FakeSchemaField("DUP", "first"),
            new FakeSchemaField("DUP", "second"),
            new FakeSchemaField(null, "null_name"),
            new FakeSchemaField("STATUS", "status"),
        };

        var index = OrdinalFieldIndex.Build(fields, static f => f.FieldName);

        // Exact ordinal matches
        AssertEqual("upper", OrdinalFieldIndex.ResolveRequired(index, "NAME").Tag, "Exact ordinal match NAME");
        AssertEqual("lower", OrdinalFieldIndex.ResolveRequired(index, "name").Tag, "Exact ordinal match name");
        AssertEqual("status", OrdinalFieldIndex.ResolveRequired(index, "STATUS").Tag, "Exact ordinal match STATUS");

        // Missing key, case mismatch, and duplicate FieldName ambiguity all throw 400 field_not_found
        foreach (var badKey in new[] { "MISSING", "Name", "status", "DUP" })
        {
            ApiException? caught = null;
            try
            {
                OrdinalFieldIndex.ResolveRequired(index, badKey);
            }
            catch (ApiException ex)
            {
                caught = ex;
            }

            AssertTrue(caught is not null, $"Expected ApiException for key {badKey}");
            AssertEqual(400, caught!.StatusCode, $"Expected HTTP 400 for key {badKey}");
            AssertEqual("field_not_found", caught.Code, $"Expected field_not_found for key {badKey}");
            AssertEqual("Every attribute key must exactly match one field.", caught.Message,
                $"Expected exact error message for key {badKey}");
        }

        return Task.CompletedTask;
    }

    private static async Task TestFeatureEditOrdinalSchemaLookupParityAsync()
    {
        static Dictionary<string, JsonElement> ParseAttributes(string json)
        {
            using var doc = JsonDocument.Parse(json);
            var dict = new Dictionary<string, JsonElement>(StringComparer.Ordinal);
            foreach (var prop in doc.RootElement.EnumerateObject())
            {
                dict[prop.Name] = prop.Value.Clone();
            }

            return dict;
        }

        static void AssertApiError(Action action, int expectedStatus, string expectedCode, string expectedMessage, string context)
        {
            try
            {
                action();
            }
            catch (ApiException ex)
            {
                AssertEqual(expectedStatus, ex.StatusCode, $"{context}: status code mismatch.");
                AssertEqual(expectedCode, ex.Code, $"{context}: error code mismatch.");
                AssertEqual(expectedMessage, ex.Message, $"{context}: error message mismatch.");
                return;
            }

            throw new InvalidOperationException($"{context}: expected ApiException({expectedStatus}, {expectedCode}) but none was thrown.");
        }

        var layer = new FeatureLayer
        {
            URI = "CIMPATH=map/parcels.xml",
            Name = "Parcels",
            SchemaAttributes = new List<ArcGIS.Desktop.Editing.Attributes.Attribute>
            {
                new() { FieldName = "NAME", FieldType = FieldType.String, IsEditable = true, IsNullable = true },
                new() { FieldName = "COUNT", FieldType = FieldType.Integer, IsEditable = true, IsNullable = false },
                new() { FieldName = "SCORE", FieldType = FieldType.Double, IsEditable = true, IsNullable = true },
                new() { FieldName = "DUP_TWO", FieldType = FieldType.String, IsEditable = true },
                new() { FieldName = "DUP_TWO", FieldType = FieldType.String, IsEditable = true },
                new() { FieldName = "DUP_THREE", FieldType = FieldType.String, IsEditable = true },
                new() { FieldName = "DUP_THREE", FieldType = FieldType.String, IsEditable = true },
                new() { FieldName = "DUP_THREE", FieldType = FieldType.String, IsEditable = true },
                new() { FieldName = "READONLY_FIELD", FieldType = FieldType.String, IsEditable = false },
                new() { FieldName = "OBJECTID", FieldType = FieldType.OID, IsEditable = true, IsSystemField = true },
                new() { FieldName = "SHAPE", FieldType = FieldType.Geometry, IsEditable = true, IsGeometryField = true },
            },
        };

        // 1. Exact ordinal match succeeds and converts types accurately.
        var validated = FeatureEditService.ValidateAttributes(
            layer,
            ParseAttributes("""{"NAME":"Alpha","COUNT":7,"SCORE":null}"""));
        AssertEqual(3, validated.Count, "Exact match should validate all three attributes.");
        AssertEqual("Alpha", (string)validated["NAME"], "String attribute mismatch.");
        AssertEqual(7, (int)validated["COUNT"], "Integer attribute mismatch.");
        AssertEqual(DBNull.Value, validated["SCORE"], "Nullable null attribute should map to DBNull.Value.");

        // 2. Missing key throws 400 field_not_found.
        AssertApiError(
            () => FeatureEditService.ValidateAttributes(layer, ParseAttributes("""{"MISSING":"x"}""")),
            400,
            "field_not_found",
            "Every attribute key must exactly match one field.",
            "Missing key");

        // 3. Case mismatch throws 400 field_not_found (strict StringComparison.Ordinal).
        AssertApiError(
            () => FeatureEditService.ValidateAttributes(layer, ParseAttributes("""{"name":"Alpha"}""")),
            400,
            "field_not_found",
            "Every attribute key must exactly match one field.",
            "Case mismatch");

        // 4. Duplicate FieldName ambiguity (2x and 3x) throws 400 field_not_found.
        AssertApiError(
            () => FeatureEditService.ValidateAttributes(layer, ParseAttributes("""{"DUP_TWO":"x"}""")),
            400,
            "field_not_found",
            "Every attribute key must exactly match one field.",
            "Duplicate FieldName (2x)");
        AssertApiError(
            () => FeatureEditService.ValidateAttributes(layer, ParseAttributes("""{"DUP_THREE":"x"}""")),
            400,
            "field_not_found",
            "Every attribute key must exactly match one field.",
            "Duplicate FieldName (3x)");

        // 5. Non-editable, system, and geometry fields still throw 403 field_not_editable.
        foreach (var forbiddenField in new[] { "READONLY_FIELD", "OBJECTID", "SHAPE" })
        {
            AssertApiError(
                () => FeatureEditService.ValidateAttributes(layer, ParseAttributes($$"""{"{{forbiddenField}}":"x"}""")),
                403,
                "field_not_editable",
                "System, geometry, and non-editable fields are forbidden.",
                $"Forbidden field {forbiddenField}");
        }

        // 6. End-to-end FeatureEditService.ModifyAsync validates pre-sorted selection digest.
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);
        var map = MapView.Active!.Map;
        map.Layers = new List<Layer> { layer };
        map.Selection = new Dictionary<MapMember, List<long>>
        {
            [layer] = new() { 30, 10, 20, 10 },
        };

        var expectedDigest = OidSelectionDigest.ComputeLayer(layer.URI, new[] { 10L, 20L, 30L });
        var service = new FeatureEditService(harness.Events);
        var modifyResult = await service.ModifyAsync(new ModifyFeaturesRequest
        {
            Confirm = true,
            ExpectedMapUri = map.URI,
            LayerUri = layer.URI,
            ExpectedContextGeneration = harness.Events.ContextGeneration,
            ExpectedEditGeneration = harness.Events.EditGeneration,
            ExpectedSelectionGeneration = harness.Events.SelectionGeneration,
            ExpectedCount = 3,
            ExpectedOidDigest = expectedDigest,
            Attributes = ParseAttributes("""{"NAME":"Updated"}"""),
        }).ConfigureAwait(false);
        AssertEqual(3, modifyResult.AffectedCount, "ModifyAsync should apply to 3 distinct selected features.");
        AssertEqual(expectedDigest, modifyResult.OidDigest, "ModifyAsync should echo the validated OID digest.");

        // Mismatched digest is rejected with 409 selection_digest_changed.
        var badDigestThrew = false;
        try
        {
            await service.ModifyAsync(new ModifyFeaturesRequest
            {
                Confirm = true,
                ExpectedMapUri = map.URI,
                LayerUri = layer.URI,
                ExpectedContextGeneration = harness.Events.ContextGeneration,
                ExpectedEditGeneration = harness.Events.EditGeneration,
                ExpectedSelectionGeneration = harness.Events.SelectionGeneration,
                ExpectedCount = 3,
                ExpectedOidDigest = new string('0', 64),
                Attributes = ParseAttributes("""{"NAME":"Updated"}"""),
            }).ConfigureAwait(false);
        }
        catch (ApiException ex)
        {
            badDigestThrew = ex.StatusCode == 409 && ex.Code == "selection_digest_changed";
        }

        AssertTrue(badDigestThrew, "ModifyAsync should reject a mismatched OID digest with 409 selection_digest_changed.");
    }

    private static bool? TryGetBool(JsonElement root, string section, string property)
    {
        if (root.ValueKind == JsonValueKind.Object &&
            root.TryGetProperty(section, out var nested) &&
            nested.ValueKind == JsonValueKind.Object &&
            nested.TryGetProperty(property, out var value) &&
            value.ValueKind is JsonValueKind.True or JsonValueKind.False)
        {
            return value.GetBoolean();
        }

        return null;
    }

    private static void AssertEqual<T>(T expected, T actual, string message)
    {
        if (!EqualityComparer<T>.Default.Equals(expected, actual))
        {
            throw new InvalidOperationException($"{message} (expected={expected}, actual={actual})");
        }
    }

    private static void AssertTrue(bool condition, string message)
    {
        if (!condition)
        {
            throw new InvalidOperationException(message);
        }
    }

    private sealed record HttpCallResult(int StatusCode, string Body, JsonElement Json)
    {
        public string? ErrorCode =>
            Json.ValueKind == JsonValueKind.Object &&
            Json.TryGetProperty("error", out var error) &&
            error.ValueKind == JsonValueKind.Object &&
            error.TryGetProperty("code", out var code)
                ? code.GetString()
                : null;
    }

    private sealed class BridgeTestHarness : IAsyncDisposable
    {
        private readonly string _tempRoot;
        private readonly string _discoveryPath;
        private readonly AuthenticatedLoopbackBridge _bridge;
        private readonly GpJobController _jobs;
        private readonly Action _onProjectChanged;
        private readonly HttpClient _http;
        private readonly int _port;
        private readonly string _token;
        private readonly string _serverSessionId;

        private BridgeTestHarness(
            string tempRoot,
            string projectPath,
            string inputFilePath,
            string outputFilePath,
            string discoveryPath,
            ProEventController events,
            GpJobController jobs,
            Action onProjectChanged,
            AuthenticatedLoopbackBridge bridge,
            int port,
            string token,
            string serverSessionId)
        {
            _tempRoot = tempRoot;
            ProjectPath = projectPath;
            InputFilePath = inputFilePath;
            OutputFilePath = outputFilePath;
            _discoveryPath = discoveryPath;
            Events = events;
            _jobs = jobs;
            _onProjectChanged = onProjectChanged;
            _bridge = bridge;
            _port = port;
            _token = token;
            _serverSessionId = serverSessionId;
            _http = new HttpClient { Timeout = TimeSpan.FromSeconds(15) };
        }

        public string ProjectPath { get; }
        public string InputFilePath { get; }
        public string OutputFilePath { get; }
        public ProEventController Events { get; }
        public int Port => _port;
        public string Token => _token;
        public string ServerSessionId => _serverSessionId;

        public static async Task<BridgeTestHarness> StartAsync(
            TimeSpan? keepAliveIdleTimeout = null,
            TimeSpan? requestReadTimeout = null,
            int? maxRequestsPerConnection = null)
        {
            var tempRoot = Path.Combine(Path.GetTempPath(), "arcgis-mcp-bridge-test-" + Guid.NewGuid().ToString("N"));
            var outputDir = Path.Combine(tempRoot, "out");
            Directory.CreateDirectory(tempRoot);
            Directory.CreateDirectory(outputDir);

            var projectPath = Path.Combine(tempRoot, "Example.aprx");
            var inputFilePath = Path.Combine(tempRoot, "roads.shp");
            var outputFilePath = Path.Combine(outputDir, "roads_copy.shp");
            await File.WriteAllTextAsync(projectPath, "aprx").ConfigureAwait(false);
            await File.WriteAllTextAsync(inputFilePath, "shp").ConfigureAwait(false);

            Project.Current = new Project { URI = projectPath, Name = "Example", ReadOnly = false };
            MapView.Active = new MapView
            {
                Map = new Map { URI = "CIMPATH=map.xml", Name = "Map" },
            };
            Geoprocessing.ExecuteToolHandler = null;

            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_ALLOW_WRITE", "1");
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_SDK_ALLOW_EDIT_COMMANDS", "1");
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_SDK_ALLOW_DISCARD_EDITS", "1");
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_SDK_ALLOW_FEATURE_EDITS", "1");
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_ALLOW_DESTRUCTIVE", "1");
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_INPUT_ROOTS", tempRoot);
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_PROJECT_ROOTS", tempRoot);
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_GP_OUTPUT_ROOT", outputDir);
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_SDK_GP_ALLOWLIST", "management.CopyFeatures");

            var options = BridgeOptions.FromEnvironment();
            if (keepAliveIdleTimeout.HasValue)
            {
                options.KeepAliveIdleTimeout = keepAliveIdleTimeout.Value;
            }

            if (requestReadTimeout.HasValue)
            {
                options.RequestReadTimeout = requestReadTimeout.Value;
            }

            if (maxRequestsPerConnection.HasValue)
            {
                options.MaxRequestsPerConnection = maxRequestsPerConnection.Value;
            }
            var serverSessionId = SecurityTokens.Create();
            var events = new ProEventController(options.EventCapacity);
            var leases = new ProjectLeaseManager(serverSessionId, options.LeaseTtl, options.ProjectRoots);
            var jobs = new GpJobController(options, events);
            Action onProjectChanged = () =>
            {
                leases.Invalidate();
                jobs.CancelAll();
            };
            events.ProjectChanged += onProjectChanged;
            events.Start();
            var edits = new EditCommandService(() => events.EditGeneration);
            var featureEdits = new FeatureEditService(events);
            var window = new LiveWindowService(events);

            var bridge = new AuthenticatedLoopbackBridge(
                options,
                serverSessionId,
                leases,
                events,
                jobs,
                edits,
                featureEdits,
                window);
            await bridge.StartAsync().ConfigureAwait(false);

            var discoveryPath = Path.Combine(options.DiscoveryDirectory, $"bridge-{Environment.ProcessId}.json");
            var discoveryJson = await File.ReadAllTextAsync(discoveryPath).ConfigureAwait(false);
            var discovery = JsonSerializer.Deserialize<DiscoveryDocument>(discoveryJson, BridgeJson.Options)!;

            return new BridgeTestHarness(
                tempRoot,
                projectPath,
                inputFilePath,
                outputFilePath,
                discoveryPath,
                events,
                jobs,
                onProjectChanged,
                bridge,
                discovery.Port,
                discovery.Token,
                discovery.ServerSessionId);
        }

        public async Task<string> AcquireLeaseAsync()
        {
            var response = await PostAsync(
                "/v1/lease/acquire",
                new
                {
                    serverSessionId = _serverSessionId,
                    expectedProjectUri = ProjectPath,
                    ttlSeconds = 45,
                },
                leaseId: null).ConfigureAwait(false);
            AssertEqual(200, response.StatusCode, $"acquire lease failed: {response.Body}");
            return response.Json.GetProperty("lease").GetProperty("leaseId").GetString()!;
        }

        public async Task<HttpCallResult> GetAsync(string path, string? leaseId)
        {
            using var request = new HttpRequestMessage(HttpMethod.Get, $"http://127.0.0.1:{_port}{path}")
            {
                Version = HttpVersion.Version11,
                VersionPolicy = HttpVersionPolicy.RequestVersionExact,
            };
            request.Headers.Host = $"127.0.0.1:{_port}";
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _token);
            request.Headers.ConnectionClose = true;
            if (leaseId is not null)
            {
                request.Headers.TryAddWithoutValidation("X-ArcGIS-Pro-Session", _serverSessionId);
                request.Headers.TryAddWithoutValidation("X-ArcGIS-Pro-Lease", leaseId);
            }

            using var response = await _http.SendAsync(request).ConfigureAwait(false);
            var text = await response.Content.ReadAsStringAsync().ConfigureAwait(false);
            using var doc = JsonDocument.Parse(text);
            return new HttpCallResult((int)response.StatusCode, text, doc.RootElement.Clone());
        }

        public async Task<HttpCallResult> PostAsync(string path, object? body, string? leaseId)
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, $"http://127.0.0.1:{_port}{path}")
            {
                Version = HttpVersion.Version11,
                VersionPolicy = HttpVersionPolicy.RequestVersionExact,
            };
            request.Headers.Host = $"127.0.0.1:{_port}";
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", _token);
            request.Headers.ConnectionClose = true;
            if (leaseId is not null)
            {
                request.Headers.TryAddWithoutValidation("X-ArcGIS-Pro-Session", _serverSessionId);
                request.Headers.TryAddWithoutValidation("X-ArcGIS-Pro-Lease", leaseId);
            }

            if (body is not null)
            {
                var bytes = JsonSerializer.SerializeToUtf8Bytes(body, BridgeJson.Options);
                var content = new ByteArrayContent(bytes);
                content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
                content.Headers.ContentLength = bytes.Length;
                request.Content = content;
            }
            else
            {
                var content = new ByteArrayContent(Array.Empty<byte>());
                content.Headers.ContentLength = 0;
                request.Content = content;
            }

            using var response = await _http.SendAsync(request).ConfigureAwait(false);
            var text = await response.Content.ReadAsStringAsync().ConfigureAwait(false);
            using var doc = JsonDocument.Parse(text);
            return new HttpCallResult((int)response.StatusCode, text, doc.RootElement.Clone());
        }

        public async ValueTask DisposeAsync()
        {
            _http.Dispose();
            await _bridge.DisposeAsync().ConfigureAwait(false);
            Events.ProjectChanged -= _onProjectChanged;
            Events.Dispose();
            await _jobs.DisposeAsync().ConfigureAwait(false);
            Geoprocessing.ExecuteToolHandler = null;
            QueuedTask.OnBeforeRun = null;
            MapView.Active = null;
            Project.Current = null;
            try
            {
                if (File.Exists(_discoveryPath))
                {
                    File.Delete(_discoveryPath);
                }
            }
            catch
            {
                // best effort cleanup
            }

            try
            {
                if (Directory.Exists(_tempRoot))
                {
                    Directory.Delete(_tempRoot, recursive: true);
                }
            }
            catch
            {
                // best effort cleanup
            }
        }
    }

    private static async Task TestKeepAliveGetReuseAndPostCloseAsync()
    {
        await using var harness = await BridgeTestHarness.StartAsync().ConfigureAwait(false);

        // 1. Consecutive GET /v1/status requests reuse a single TCP connection.
        using (var tcp = new TcpClient())
        {
            await tcp.ConnectAsync(IPAddress.Loopback, harness.Port).ConfigureAwait(false);
            using var stream = tcp.GetStream();

            for (var i = 0; i < 3; i++)
            {
                var req =
                    $"GET /v1/status HTTP/1.1\r\n" +
                    $"Host: 127.0.0.1:{harness.Port}\r\n" +
                    $"Authorization: Bearer {harness.Token}\r\n" +
                    "Connection: keep-alive\r\n\r\n";
                var reqBytes = Encoding.ASCII.GetBytes(req);
                await stream.WriteAsync(reqBytes).ConfigureAwait(false);

                var (status, headers, body) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
                AssertEqual(200, status, $"GET #{i + 1} failed: {body}");
                AssertTrue(
                    headers.TryGetValue("Connection", out var conn) &&
                    string.Equals(conn, "keep-alive", StringComparison.OrdinalIgnoreCase),
                    $"Expected Connection: keep-alive on GET #{i + 1}, got '{conn}'");
                AssertTrue(
                    headers.TryGetValue("Keep-Alive", out var keepAliveHeader) &&
                    keepAliveHeader.Contains("timeout=", StringComparison.OrdinalIgnoreCase) &&
                    keepAliveHeader.Contains("max=", StringComparison.OrdinalIgnoreCase),
                    $"Expected Keep-Alive: timeout=..., max=... on GET #{i + 1}, got '{keepAliveHeader}'");
                using var doc = JsonDocument.Parse(body);
                AssertEqual(true, doc.RootElement.GetProperty("ok").GetBoolean(), $"GET #{i + 1} ok != true");
            }

            // 2. GET with Connection: close closes cleanly after response.
            var closeReq =
                $"GET /v1/status HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{harness.Port}\r\n" +
                $"Authorization: Bearer {harness.Token}\r\n" +
                "Connection: close\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(closeReq)).ConfigureAwait(false);
            var (closeStatus, closeHeaders, closeBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(200, closeStatus, $"GET close failed: {closeBody}");
            AssertTrue(
                closeHeaders.TryGetValue("Connection", out var closeConn) &&
                string.Equals(closeConn, "close", StringComparison.OrdinalIgnoreCase),
                $"Expected Connection: close, got '{closeConn}'");

            var eofBuf = new byte[1];
            var eofRead = await stream.ReadAsync(eofBuf).ConfigureAwait(false);
            AssertEqual(0, eofRead, "Expected server to close socket after Connection: close");
        }

        // 3. POST requests always return Connection: close and close the socket even if client asks for keep-alive.
        using (var postTcp = new TcpClient())
        {
            await postTcp.ConnectAsync(IPAddress.Loopback, harness.Port).ConfigureAwait(false);
            using var stream = postTcp.GetStream();

            var bodyBytes = JsonSerializer.SerializeToUtf8Bytes(
                new
                {
                    serverSessionId = harness.ServerSessionId,
                    expectedProjectUri = harness.ProjectPath,
                    ttlSeconds = 45,
                },
                BridgeJson.Options);
            var postHeaders =
                $"POST /v1/lease/acquire HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{harness.Port}\r\n" +
                $"Authorization: Bearer {harness.Token}\r\n" +
                "Content-Type: application/json\r\n" +
                $"Content-Length: {bodyBytes.Length}\r\n" +
                "Connection: keep-alive\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(postHeaders)).ConfigureAwait(false);
            await stream.WriteAsync(bodyBytes).ConfigureAwait(false);

            var (postStatus, respHeaders, respBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(200, postStatus, $"POST /v1/lease/acquire failed: {respBody}");
            AssertTrue(
                respHeaders.TryGetValue("Connection", out var postConn) &&
                string.Equals(postConn, "close", StringComparison.OrdinalIgnoreCase),
                $"Expected Connection: close on POST, got '{postConn}'");

            var eofBuf = new byte[1];
            var eofRead = await stream.ReadAsync(eofBuf).ConfigureAwait(false);
            AssertEqual(0, eofRead, "Expected server to close socket after POST response");
        }

        // 4. Pipelined bytes on a single write are rejected with 400 pipelining_forbidden.
        using (var pipeTcp = new TcpClient())
        {
            await pipeTcp.ConnectAsync(IPAddress.Loopback, harness.Port).ConfigureAwait(false);
            using var stream = pipeTcp.GetStream();
            var singleGet =
                $"GET /v1/status HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{harness.Port}\r\n" +
                $"Authorization: Bearer {harness.Token}\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(singleGet + singleGet)).ConfigureAwait(false);
            var (pipeStatus, _, pipeBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(400, pipeStatus, $"Expected 400 on pipelined requests: {pipeBody}");
            using var pipeDoc = JsonDocument.Parse(pipeBody);
            AssertEqual(
                "pipelining_forbidden",
                pipeDoc.RootElement.GetProperty("error").GetProperty("code").GetString(),
                $"Expected pipelining_forbidden, got {pipeBody}");
        }

        // 5. Silent idle close before next-request bytes vs 408 request_timeout on stalled partial headers.
        await using var shortHarness = await BridgeTestHarness.StartAsync(
            keepAliveIdleTimeout: TimeSpan.FromMilliseconds(150),
            requestReadTimeout: TimeSpan.FromMilliseconds(150)).ConfigureAwait(false);

        using (var idleTcp = new TcpClient())
        {
            await idleTcp.ConnectAsync(IPAddress.Loopback, shortHarness.Port).ConfigureAwait(false);
            using var stream = idleTcp.GetStream();
            var getReq =
                $"GET /v1/status HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{shortHarness.Port}\r\n" +
                $"Authorization: Bearer {shortHarness.Token}\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(getReq)).ConfigureAwait(false);
            var (idleStatus, _, idleBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(200, idleStatus, $"Initial GET before idle timeout failed: {idleBody}");

            // Do not send any bytes; server should close silently with 0 bytes (EOF) after idle timeout.
            var eofBuf = new byte[16];
            var eofRead = await stream.ReadAsync(eofBuf).ConfigureAwait(false);
            AssertEqual(0, eofRead, "Expected silent EOF close after keep-alive idle timeout.");
        }

        using (var stallTcp = new TcpClient())
        {
            await stallTcp.ConnectAsync(IPAddress.Loopback, shortHarness.Port).ConfigureAwait(false);
            using var stream = stallTcp.GetStream();
            var getReq =
                $"GET /v1/status HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{shortHarness.Port}\r\n" +
                $"Authorization: Bearer {shortHarness.Token}\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(getReq)).ConfigureAwait(false);
            var (firstStatus, _, firstBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(200, firstStatus, $"Initial GET before stalled follow-up failed: {firstBody}");

            // Send partial headers and stall: server should return 408 request_timeout.
            await stream.WriteAsync(Encoding.ASCII.GetBytes("GET /v1/status HTTP/1.1\r\nHost: ")).ConfigureAwait(false);
            var (stallStatus, _, stallBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(408, stallStatus, $"Expected 408 on stalled partial headers: {stallBody}");
            using var stallDoc = JsonDocument.Parse(stallBody);
            AssertEqual(
                "request_timeout",
                stallDoc.RootElement.GetProperty("error").GetProperty("code").GetString(),
                $"Expected request_timeout, got {stallBody}");
        }

        // 6. Idle peer disconnect on keep-alive closes cleanly, while an IOException during dispatch
        //    on a follow-up keep-alive request still returns HTTP 500 internal_error (not silent EOF).
        using (var disconnectTcp = new TcpClient())
        {
            await disconnectTcp.ConnectAsync(IPAddress.Loopback, harness.Port).ConfigureAwait(false);
            using var stream = disconnectTcp.GetStream();
            var getReq =
                $"GET /v1/status HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{harness.Port}\r\n" +
                $"Authorization: Bearer {harness.Token}\r\n" +
                "Connection: keep-alive\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(getReq)).ConfigureAwait(false);
            var (firstStatus, _, firstBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(200, firstStatus, $"Initial GET before idle disconnect failed: {firstBody}");

            // Abruptly reset the socket while idle; server should clean up without breaking subsequent clients.
            disconnectTcp.Client.LingerState = new LingerOption(true, 0);
        }

        using (var ioErrTcp = new TcpClient())
        {
            await ioErrTcp.ConnectAsync(IPAddress.Loopback, harness.Port).ConfigureAwait(false);
            using var stream = ioErrTcp.GetStream();
            var getReq =
                $"GET /v1/status HTTP/1.1\r\n" +
                $"Host: 127.0.0.1:{harness.Port}\r\n" +
                $"Authorization: Bearer {harness.Token}\r\n" +
                "Connection: keep-alive\r\n\r\n";
            await stream.WriteAsync(Encoding.ASCII.GetBytes(getReq)).ConfigureAwait(false);
            var (firstStatus, _, firstBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
            AssertEqual(200, firstStatus, $"Initial GET before dispatch IOException failed: {firstBody}");

            QueuedTask.OnBeforeRun = () => throw new FileNotFoundException("Simulated missing file during dispatch.");
            try
            {
                await stream.WriteAsync(Encoding.ASCII.GetBytes(getReq)).ConfigureAwait(false);
                var (errStatus, errHeaders, errBody) = await ReadRawHttpResponseAsync(stream).ConfigureAwait(false);
                AssertEqual(500, errStatus, $"Expected HTTP 500 when dispatch throws FileNotFoundException on follow-up keep-alive GET: {errBody}");
                AssertTrue(
                    errHeaders.TryGetValue("Connection", out var errConn) &&
                    string.Equals(errConn, "close", StringComparison.OrdinalIgnoreCase),
                    $"Expected Connection: close on 500 error, got '{errConn}'");
                using var errDoc = JsonDocument.Parse(errBody);
                AssertEqual(
                    "internal_error",
                    errDoc.RootElement.GetProperty("error").GetProperty("code").GetString(),
                    $"Expected internal_error code, got {errBody}");
            }
            finally
            {
                QueuedTask.OnBeforeRun = null;
            }
        }
    }

    private static async Task<(int StatusCode, Dictionary<string, string> Headers, string Body)> ReadRawHttpResponseAsync(
        NetworkStream stream)
    {
        var received = new List<byte>(4096);
        var buf = new byte[4096];
        var headerEnd = -1;
        while (headerEnd < 0)
        {
            var n = await stream.ReadAsync(buf).ConfigureAwait(false);
            if (n == 0)
            {
                throw new InvalidOperationException("Unexpected EOF while reading HTTP response headers.");
            }

            for (var i = 0; i < n; i++)
            {
                received.Add(buf[i]);
            }

            for (var i = 0; i <= received.Count - 4; i++)
            {
                if (received[i] == '\r' && received[i + 1] == '\n' &&
                    received[i + 2] == '\r' && received[i + 3] == '\n')
                {
                    headerEnd = i;
                    break;
                }
            }
        }

        var headerText = Encoding.ASCII.GetString(received.Take(headerEnd).ToArray());
        var lines = headerText.Split("\r\n", StringSplitOptions.None);
        var statusParts = lines[0].Split(' ', 3);
        var statusCode = int.Parse(statusParts[1]);
        var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        foreach (var line in lines.Skip(1))
        {
            var idx = line.IndexOf(':');
            if (idx > 0)
            {
                headers[line[..idx].Trim()] = line[(idx + 1)..].Trim();
            }
        }

        var contentLength = int.Parse(headers["Content-Length"]);
        var bodyStart = headerEnd + 4;
        var bodyBytes = new byte[contentLength];
        var already = received.Count - bodyStart;
        if (already > 0)
        {
            received.CopyTo(bodyStart, bodyBytes, 0, already);
        }

        var offset = already;
        while (offset < contentLength)
        {
            var n = await stream.ReadAsync(bodyBytes.AsMemory(offset, contentLength - offset)).ConfigureAwait(false);
            if (n == 0)
            {
                throw new InvalidOperationException("Unexpected EOF while reading HTTP response body.");
            }

            offset += n;
        }

        return (statusCode, headers, Encoding.UTF8.GetString(bodyBytes));
    }
}
