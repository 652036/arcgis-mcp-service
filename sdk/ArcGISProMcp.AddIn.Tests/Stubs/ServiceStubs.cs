using ArcGISProMcp.AddIn.Bridge;
using ArcGISProMcp.AddIn.Events;

namespace ArcGISProMcp.AddIn.Editing
{
    internal sealed class EditCommandService
    {
        private readonly Func<long> _getEditGeneration;

        internal EditCommandService(Func<long> getEditGeneration)
        {
            _getEditGeneration = getEditGeneration;
        }

        internal Task<EditStatusSnapshot> GetStatusAsync() =>
            Task.FromResult(new EditStatusSnapshot(true, false, true, false, true, "map://main", _getEditGeneration(), false, false));

        internal Task<EditStatusSnapshot> UndoAsync(ConfirmedCommandRequest request) => GetStatusAsync();
        internal Task<EditStatusSnapshot> RedoAsync(ConfirmedCommandRequest request) => GetStatusAsync();
        internal Task<EditStatusSnapshot> SaveAsync(ConfirmedCommandRequest request) => GetStatusAsync();
        internal Task<EditStatusSnapshot> DiscardAsync(ConfirmedCommandRequest request) => GetStatusAsync();
    }

    internal sealed class FeatureEditService
    {
        internal FeatureEditService(ProEventController events) { }

        internal Task<FeatureEditSnapshot> CreateAsync(CreateFeatureRequest request) =>
            throw new NotSupportedException();

        internal Task<FeatureEditSnapshot> ModifyAsync(ModifyFeaturesRequest request) =>
            throw new NotSupportedException();

        internal Task<FeatureEditSnapshot> DeleteAsync(DeleteFeaturesRequest request) =>
            throw new NotSupportedException();
    }
}
