using System.Diagnostics;
using System.Net;
using System.Net.Http;
using System.Net.Http.Headers;
using ArcGIS.Desktop.Core;
using ArcGIS.Desktop.Core.Geoprocessing;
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

        public static async Task<BridgeTestHarness> StartAsync()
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
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_INPUT_ROOTS", tempRoot);
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_PROJECT_ROOTS", tempRoot);
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_GP_OUTPUT_ROOT", outputDir);
            Environment.SetEnvironmentVariable("ARCGIS_PRO_MCP_SDK_GP_ALLOWLIST", "management.CopyFeatures");

            var options = BridgeOptions.FromEnvironment();
            var serverSessionId = SecurityTokens.Create();
            var events = new ProEventController(options.EventCapacity);
            events.Start();
            var leases = new ProjectLeaseManager(serverSessionId, options.LeaseTtl, options.ProjectRoots);
            var jobs = new GpJobController(options, events);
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
            Events.Dispose();
            await _jobs.DisposeAsync().ConfigureAwait(false);
            Geoprocessing.ExecuteToolHandler = null;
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
}
