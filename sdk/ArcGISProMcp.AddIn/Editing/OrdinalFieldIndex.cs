using ArcGISProMcp.AddIn.Bridge;

namespace ArcGISProMcp.AddIn.Editing;

internal static class OrdinalFieldIndex
{
    internal static Dictionary<string, TField?> Build<TField>(
        IEnumerable<TField> fields,
        Func<TField, string?> getFieldName)
        where TField : class
    {
        var index = new Dictionary<string, TField?>(StringComparer.Ordinal);
        foreach (var field in fields)
        {
            var name = getFieldName(field);
            if (name is null)
            {
                continue;
            }

            if (index.ContainsKey(name))
            {
                index[name] = null;
            }
            else
            {
                index.Add(name, field);
            }
        }

        return index;
    }

    internal static TField ResolveRequired<TField>(
        Dictionary<string, TField?> index,
        string key)
        where TField : class
    {
        if (!index.TryGetValue(key, out var match) || match is null)
        {
            throw new ApiException(400, "field_not_found", "Every attribute key must exactly match one field.");
        }

        return match;
    }
}
