using System.Collections;
using ArcGIS.Desktop.Mapping;

namespace ArcGIS.Core.Data
{
    public enum FieldType
    {
        SmallInteger,
        Integer,
        Single,
        Double,
        String,
        Date,
        OID,
        Geometry,
        Blob,
        Raster,
        GUID,
        GlobalID,
        XML,
        BigInteger,
        DateOnly,
        TimeOnly,
        TimestampOffset,
    }

    public sealed class FeatureClassDefinition : IDisposable
    {
        public SpatialReference? SpatialReference { get; set; } = new();
        public SpatialReference? GetSpatialReference() => SpatialReference;
        public void Dispose() { }
    }

    public sealed class FeatureClass : IDisposable
    {
        public FeatureClassDefinition Definition { get; set; } = new();
        public FeatureClassDefinition GetDefinition() => Definition;
        public void Dispose() { }
    }
}

namespace ArcGIS.Core.Geometry
{
    public enum esriGeometryType
    {
        esriGeometryPoint,
        esriGeometryPolyline,
        esriGeometryPolygon,
    }

    public class Geometry { }
    public sealed class MapPoint : Geometry { }
    public sealed class Polyline : Geometry { }
    public sealed class Polygon : Geometry { }

    public static class MapPointBuilderEx
    {
        public static MapPoint CreateMapPoint(double x, double y, SpatialReference? sr) => new();
    }

    public static class PolylineBuilderEx
    {
        public static Polyline CreatePolyline(IEnumerable<MapPoint> points, SpatialReference? sr) => new();
    }

    public static class PolygonBuilderEx
    {
        public static Polygon CreatePolygon(IEnumerable<MapPoint> points, SpatialReference? sr) => new();
    }
}

namespace ArcGIS.Desktop.Editing
{
    public enum EditOperationType
    {
        Short,
        Long,
    }

    public sealed class EditOperation
    {
        public string Name { get; set; } = string.Empty;
        public bool SelectNewFeatures { get; set; }
        public bool SelectModifiedFeatures { get; set; }
        public EditOperationType EditOperationType { get; set; }
        public bool ShowModalMessageAfterFailure { get; set; }
        public bool ShowProgressor { get; set; }
        public bool IsEmpty { get; private set; } = true;
        public static Func<EditOperation, bool>? OnExecute { get; set; }

        public void Create(FeatureLayer layer, Dictionary<string, object> attributes) => IsEmpty = false;
        public void Modify(FeatureLayer layer, long objectId, Dictionary<string, object> attributes) => IsEmpty = false;
        public void Delete(FeatureLayer layer, IEnumerable<long> objectIds) => IsEmpty = false;
        public bool Execute() => OnExecute is not null ? OnExecute(this) : true;
    }
}

namespace ArcGIS.Desktop.Editing.Attributes
{
    public sealed class Attribute
    {
        public string FieldName { get; set; } = string.Empty;
        public bool IsEditable { get; set; } = true;
        public bool IsSystemField { get; set; }
        public bool IsGeometryField { get; set; }
        public bool IsNullable { get; set; } = true;
        public ArcGIS.Core.Data.FieldType FieldType { get; set; } = ArcGIS.Core.Data.FieldType.String;
    }

    public sealed class Inspector : IEnumerable<Attribute>
    {
        private List<Attribute> _attributes = new();

        public void LoadSchema(FeatureLayer layer)
        {
            _attributes = new List<Attribute>(layer.SchemaAttributes);
        }

        public IEnumerator<Attribute> GetEnumerator() => _attributes.GetEnumerator();
        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }
}

namespace ArcGIS.Desktop.Core
{
    public sealed class Project
    {
        public static Project? Current { get; set; }
        public string URI { get; set; } = string.Empty;
        public string Name { get; set; } = string.Empty;
        public bool ReadOnly { get; set; }
        public bool IsEditingEnabled { get; set; } = true;
        public bool HasEdits { get; set; }
        public Func<Task<bool>>? OnSaveEdits { get; set; }
        public Func<Task<bool>>? OnDiscardEdits { get; set; }

        public Task<bool> SaveEditsAsync()
        {
            if (OnSaveEdits is not null)
            {
                return OnSaveEdits();
            }

            HasEdits = false;
            return Task.FromResult(true);
        }

        public Task<bool> DiscardEditsAsync()
        {
            if (OnDiscardEdits is not null)
            {
                return OnDiscardEdits();
            }

            HasEdits = false;
            return Task.FromResult(true);
        }
    }
}

namespace ArcGIS.Desktop.Core.Events
{
    public sealed class ProjectEventArgs { }

    public static class ProjectOpenedEvent
    {
        private static Action<ProjectEventArgs>? _handler;
        public static void Subscribe(Action<ProjectEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<ProjectEventArgs> handler) => _handler -= handler;
        public static void Publish(ProjectEventArgs args) => _handler?.Invoke(args);
    }

    public static class ProjectClosedEvent
    {
        private static Action<ProjectEventArgs>? _handler;
        public static void Subscribe(Action<ProjectEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<ProjectEventArgs> handler) => _handler -= handler;
        public static void Publish(ProjectEventArgs args) => _handler?.Invoke(args);
    }
}

namespace ArcGIS.Desktop.Core.Geoprocessing
{
    [Flags]
    public enum GPExecuteToolFlags
    {
        None = 0,
        GPThread = 1,
        AddOutputsToMap = 2,
    }

    public interface IGPResult
    {
        bool IsCanceled { get; }
        bool IsFailed { get; }
        int ErrorCode { get; }
        string? ReturnValue { get; }
    }

    public sealed class FakeGPResult : IGPResult
    {
        public bool IsCanceled { get; init; }
        public bool IsFailed { get; init; }
        public int ErrorCode { get; init; }
        public string? ReturnValue { get; init; }
    }

    public static class Geoprocessing
    {
        public static Func<string, IReadOnlyList<string>, IEnumerable<KeyValuePair<string, string>>, CancellationToken, Action<string, object>, GPExecuteToolFlags, Task<IGPResult>>?
            ExecuteToolHandler { get; set; }

        public static IReadOnlyList<string> MakeValueArray(params object[] parameters) =>
            parameters.Select(value => value?.ToString() ?? string.Empty).ToArray();

        public static Task<IGPResult> ExecuteToolAsync(
            string toolName,
            IReadOnlyList<string> values,
            IEnumerable<KeyValuePair<string, string>> environments,
            CancellationToken cancellationToken,
            Action<string, object> onEvent,
            GPExecuteToolFlags flags)
        {
            if (ExecuteToolHandler is not null)
            {
                return ExecuteToolHandler(toolName, values, environments, cancellationToken, onEvent, flags);
            }

            return Task.FromResult<IGPResult>(new FakeGPResult());
        }
    }
}

namespace ArcGIS.Desktop.Editing.Events
{
    public sealed class EditCompletedEventArgs { }

    public static class EditCompletedEvent
    {
        private static Func<EditCompletedEventArgs, Task>? _handler;
        public static void Subscribe(Func<EditCompletedEventArgs, Task> handler) => _handler += handler;
        public static void Unsubscribe(Func<EditCompletedEventArgs, Task> handler) => _handler -= handler;
    }
}

namespace ArcGIS.Desktop.Framework
{
    public sealed class FakeDispatcher
    {
        public Task<T> InvokeAsync<T>(Func<T> callback) => Task.FromResult(callback());
    }

    public sealed class FakeApplication
    {
        public FakeDispatcher Dispatcher { get; } = new();
    }

    public sealed class FakePaneCollection
    {
        public object? ActivePane { get; set; }
    }

    public interface ITablePane
    {
        MapMember? MapMember { get; }
    }

    public enum TableViewMode
    {
        eAllRecords,
    }

    public sealed class OperationManager
    {
        public bool CanUndo { get; set; }
        public bool CanRedo { get; set; }
        public Func<Task>? OnUndo { get; set; }
        public Func<Task>? OnRedo { get; set; }

        public Task UndoAsync() => OnUndo is not null ? OnUndo() : Task.CompletedTask;
        public Task RedoAsync() => OnRedo is not null ? OnRedo() : Task.CompletedTask;
    }

    public static class FrameworkApplication
    {
        public static FakeApplication Current { get; } = new();
        public static FakePaneCollection Panes { get; } = new();
    }

    public static class FrameworkExtender
    {
        public static void OpenTablePane(FakePaneCollection panes, StandaloneTable table, TableViewMode mode) { }
    }
}

namespace ArcGIS.Desktop.Framework.Events
{
    public sealed class PaneEventArgs { }

    public static class ActivePaneChangedEvent
    {
        private static Action<PaneEventArgs>? _handler;
        public static void Subscribe(Action<PaneEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<PaneEventArgs> handler) => _handler -= handler;
    }
}

namespace ArcGIS.Desktop.Framework.Threading.Tasks
{
    public static class QueuedTask
    {
        private static int _runCount;

        public static int RunCount => Volatile.Read(ref _runCount);

        public static Action? OnBeforeRun { get; set; }

        public static void ResetRunCount() => Interlocked.Exchange(ref _runCount, 0);

        public static Task<T> Run<T>(Func<T> action)
        {
            Interlocked.Increment(ref _runCount);
            return Task.Run(() =>
            {
                OnBeforeRun?.Invoke();
                return action();
            });
        }

        public static Task Run(Action action)
        {
            Interlocked.Increment(ref _runCount);
            return Task.Run(() =>
            {
                OnBeforeRun?.Invoke();
                action();
            });
        }
    }
}

namespace ArcGIS.Desktop.Layouts
{
    public sealed class Layout
    {
        public string URI { get; set; } = string.Empty;
    }

    public sealed class LayoutView
    {
        public static LayoutView? Active { get; set; }
        public MapView? ActivatedMapView { get; set; }
        public Layout Layout { get; set; } = new();
    }
}

namespace ArcGIS.Desktop.Layouts.Events
{
    public enum ElementEventHint
    {
        None,
        MapFrameActivated,
        MapFrameDeactivated,
        MapFrameNavigated,
    }

    public sealed class ElementEventArgs
    {
        public ElementEventHint Hint { get; set; }
    }

    public static class ElementEvent
    {
        private static Action<ElementEventArgs>? _handler;
        public static void Subscribe(Action<ElementEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<ElementEventArgs> handler) => _handler -= handler;
    }
}

namespace ArcGIS.Desktop.Mapping
{
    public sealed class SpatialReference
    {
        public int Wkid { get; set; } = 3857;
        public string Name { get; set; } = "WGS 1984 Web Mercator";
    }

    public sealed class Camera
    {
        public double X { get; set; }
        public double Y { get; set; }
        public double Z { get; set; }
        public double Scale { get; set; } = 10_000;
        public double Heading { get; set; }
        public double Pitch { get; set; } = -90;
        public double Roll { get; set; }
        public SpatialReference? SpatialReference { get; set; } = new();
    }

    public sealed class TimeRange
    {
        public DateTime? Start { get; set; }
        public DateTime? End { get; set; }
    }

    public class MapMember
    {
        public string URI { get; set; } = string.Empty;
        public string Name { get; set; } = string.Empty;
        public Map? Map { get; set; }
    }

    public class Layer : MapMember { }

    public class FeatureLayer : Layer
    {
        public bool Editable { get; set; } = true;
        public ArcGIS.Core.Geometry.esriGeometryType ShapeType { get; set; } = ArcGIS.Core.Geometry.esriGeometryType.esriGeometryPoint;
        public ArcGIS.Core.Data.FeatureClass? FeatureClass { get; set; } = new();
        public List<ArcGIS.Desktop.Editing.Attributes.Attribute> SchemaAttributes { get; set; } = new();

        public bool CanEditData() => Editable;
        public ArcGIS.Core.Data.FeatureClass? GetFeatureClass() => FeatureClass;
    }

    public class StandaloneTable : MapMember { }

    public sealed class SelectionSet
    {
        private readonly Dictionary<MapMember, List<long>> _selection;

        public SelectionSet(Dictionary<MapMember, List<long>>? selection = null)
        {
            _selection = selection ?? new Dictionary<MapMember, List<long>>();
        }

        public Dictionary<MapMember, List<long>> ToDictionary() => new(_selection);

        public Dictionary<T, List<long>> ToDictionary<T>() where T : MapMember
        {
            var result = new Dictionary<T, List<long>>();
            foreach (var pair in _selection)
            {
                if (pair.Key is T typed)
                {
                    result[typed] = new List<long>(pair.Value);
                }
            }

            return result;
        }
    }

    public sealed class Map
    {
        public string URI { get; set; } = string.Empty;
        public string Name { get; set; } = "Map";
        public ArcGIS.Desktop.Framework.OperationManager OperationManager { get; set; } = new();
        public List<Layer> Layers { get; set; } = new();
        public Dictionary<MapMember, List<long>> Selection { get; set; } = new();

        public IReadOnlyList<Layer> GetLayersAsFlattenedList() => Layers;
        public IReadOnlyList<StandaloneTable> GetStandaloneTablesAsFlattenedList() => Array.Empty<StandaloneTable>();
        public SelectionSet GetSelection() => new(Selection);
    }

    public sealed class MapView
    {
        public static MapView? Active { get; set; }
        public Map Map { get; set; } = new();
        public Camera Camera { get; set; } = new();
        public TimeRange? Time { get; set; }
        public Action<bool>? OnRedraw { get; set; }

        public bool ZoomTo(Camera camera, TimeSpan duration) => true;
        public bool ZoomTo(Layer layer, bool selectedOnly, TimeSpan duration, bool maintainViewDirection) => true;
        public void Redraw(bool clearCache) => OnRedraw?.Invoke(clearCache);
        public IReadOnlyList<Layer> GetSelectedLayers() => Array.Empty<Layer>();
    }
}

namespace ArcGIS.Desktop.Mapping.Events
{
    public sealed class ActiveMapViewChangedEventArgs { }
    public sealed class MapViewCameraChangedEventArgs { }
    public sealed class MapSelectionChangedEventArgs { }
    public sealed class MapViewTimeChangedEventArgs { }

    public sealed class MapViewEventArgs
    {
        public MapView? MapView { get; set; }
    }

    public static class ActiveMapViewChangedEvent
    {
        private static Action<ActiveMapViewChangedEventArgs>? _handler;
        public static void Subscribe(Action<ActiveMapViewChangedEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<ActiveMapViewChangedEventArgs> handler) => _handler -= handler;
    }

    public static class MapViewCameraChangedEvent
    {
        private static Action<MapViewCameraChangedEventArgs>? _handler;
        public static void Subscribe(Action<MapViewCameraChangedEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<MapViewCameraChangedEventArgs> handler) => _handler -= handler;
    }

    public static class TOCSelectionChangedEvent
    {
        private static Action<MapViewEventArgs>? _handler;
        public static void Subscribe(Action<MapViewEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<MapViewEventArgs> handler) => _handler -= handler;
    }

    public static class MapSelectionChangedEvent
    {
        private static Action<MapSelectionChangedEventArgs>? _handler;
        public static void Subscribe(Action<MapSelectionChangedEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<MapSelectionChangedEventArgs> handler) => _handler -= handler;
    }

    public static class DrawCompleteEvent
    {
        private static Action<MapViewEventArgs>? _handler;
        public static void Subscribe(Action<MapViewEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<MapViewEventArgs> handler) => _handler -= handler;
        public static void Publish(MapViewEventArgs args) => _handler?.Invoke(args);
    }

    public static class MapViewTimeChangedEvent
    {
        private static Action<MapViewTimeChangedEventArgs>? _handler;
        public static void Subscribe(Action<MapViewTimeChangedEventArgs> handler) => _handler += handler;
        public static void Unsubscribe(Action<MapViewTimeChangedEventArgs> handler) => _handler -= handler;
    }
}
