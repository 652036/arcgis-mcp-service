using ArcGISProMcp.AddIn.Bridge;
using ArcGISProMcp.AddIn.Events;

namespace ArcGISProMcp.AddIn.Editing
{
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
