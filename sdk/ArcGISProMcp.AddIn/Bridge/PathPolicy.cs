namespace ArcGISProMcp.AddIn.Bridge;

internal static class PathPolicy
{
    internal static IReadOnlyList<string> ParseRoots(string? value, string settingName)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            return Array.Empty<string>();
        }

        return value
            .Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries)
            .Select(item => NormalizeConfiguredRoot(item.Trim('"'), settingName))
            .Distinct(StringComparer.OrdinalIgnoreCase)
            .ToArray();
    }

    internal static string? ParseOptionalRoot(string? value, string settingName) =>
        string.IsNullOrWhiteSpace(value) ? null : NormalizeConfiguredRoot(value.Trim().Trim('"'), settingName);

    internal static string ValidateInput(string value, IReadOnlyList<string> roots, string label)
    {
        if (roots.Count == 0)
        {
            throw new ApiException(
                503,
                "input_roots_required",
                "SDK geoprocessing requires ARCGIS_PRO_MCP_INPUT_ROOTS.");
        }

        var path = NormalizeAbsoluteForRequest(value, label);
        RequireUnderAnyRoot(path, roots, label, "ARCGIS_PRO_MCP_INPUT_ROOTS");
        return path;
    }

    internal static string ValidateOutput(string value, string? outputRoot, string label)
    {
        if (string.IsNullOrWhiteSpace(outputRoot))
        {
            throw new ApiException(
                503,
                "gp_output_root_required",
                "SDK geoprocessing requires ARCGIS_PRO_MCP_GP_OUTPUT_ROOT.");
        }

        var path = NormalizeAbsoluteForRequest(value, label);
        if (ContainsExternalConnectionFile(path))
        {
            throw new ApiException(
                403,
                "external_output_forbidden",
                $"{label} must not target an enterprise or server connection file.");
        }

        RequireUnderAnyRoot(path, new[] { outputRoot }, label, "ARCGIS_PRO_MCP_GP_OUTPUT_ROOT");
        return path;
    }

    internal static void ValidateProject(string value, IReadOnlyList<string> roots)
    {
        if (roots.Count == 0)
        {
            RejectUnconfiguredProjectUnc(value);
        }

        var path = NormalizeAbsoluteForRequest(value, "expectedProjectUri");
        if (roots.Count == 0)
        {
            RejectUnconfiguredProjectUnc(path);
            return;
        }

        RequireUnderAnyRoot(path, roots, "expectedProjectUri", "ARCGIS_PRO_MCP_PROJECT_ROOTS");
    }

    private static void RejectUnconfiguredProjectUnc(string path)
    {
        if (IsUncPath(path))
        {
            throw new ApiException(
                403,
                "unc_path_forbidden",
                "expectedProjectUri must not use a UNC path when ARCGIS_PRO_MCP_PROJECT_ROOTS is unset.");
        }
    }

    private static string NormalizeAbsoluteForRequest(string value, string label)
    {
        try
        {
            ValidateRawPathString(value, label);
            return NormalizeAbsolute(value.Trim().Trim('"'), label);
        }
        catch (Exception ex) when (ex is InvalidOperationException or ArgumentException or
                                   NotSupportedException or PathTooLongException or IOException or
                                   UnauthorizedAccessException)
        {
            throw new ApiException(400, "absolute_path_required", $"{label} must be an absolute local path.");
        }
    }

    private static void ValidateRawPathString(string value, string settingName)
    {
        if (string.IsNullOrWhiteSpace(value))
        {
            throw new InvalidOperationException($"{settingName} must contain absolute local paths.");
        }

        if (value.Contains(';', StringComparison.Ordinal))
        {
            throw new InvalidOperationException($"{settingName} must not contain semicolons.");
        }

        if (HasControlChars(value))
        {
            throw new InvalidOperationException($"{settingName} must not contain control characters.");
        }

        if (HasAmbiguousWin32Component(value))
        {
            throw new InvalidOperationException($"{settingName} must not contain ambiguous Windows path components.");
        }
    }

    private static string NormalizeAbsolute(string value, string settingName)
    {
        ValidateRawPathString(value, settingName);

        var cleaned = value.Trim().Trim('"');
        if (IsDevicePath(cleaned))
        {
            throw new InvalidOperationException($"{settingName} must not use a device path.");
        }

        if (HasNtfsAds(cleaned))
        {
            throw new InvalidOperationException($"{settingName} must not contain NTFS alternate data streams.");
        }

        if (string.IsNullOrWhiteSpace(cleaned) || !Path.IsPathFullyQualified(cleaned))
        {
            throw new InvalidOperationException($"{settingName} must contain absolute local paths.");
        }

        var fullPath = ResolveExistingLinks(Path.GetFullPath(cleaned));
        if (HasAmbiguousWin32Component(fullPath))
        {
            throw new InvalidOperationException($"{settingName} resolved to an ambiguous Windows path component.");
        }

        var pathRoot = Path.GetPathRoot(fullPath);
        return string.Equals(fullPath, pathRoot, StringComparison.OrdinalIgnoreCase)
            ? fullPath
            : fullPath.TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar);
    }

    private static bool HasControlChars(string value)
    {
        foreach (var ch in value)
        {
            if (ch < 32 || ch == 127)
            {
                return true;
            }
        }

        return false;
    }

    private static bool IsDevicePath(string value)
    {
        var normalized = value.Trim().Trim('"').Replace('/', '\\');
        return normalized.StartsWith("\\\\?\\", StringComparison.Ordinal) ||
               normalized.StartsWith("\\\\.\\", StringComparison.Ordinal) ||
               normalized.StartsWith("\\??\\", StringComparison.Ordinal);
    }

    private static bool IsUncPath(string value)
    {
        var cleaned = value.Trim().Trim('"');
        if (cleaned.StartsWith("\\\\", StringComparison.Ordinal))
        {
            return true;
        }

        var normalized = cleaned.Replace('/', '\\');
        return normalized.StartsWith("\\\\", StringComparison.Ordinal) &&
               !normalized.StartsWith("\\\\\\", StringComparison.Ordinal);
    }

    private static bool HasDrivePrefix(string value) =>
        value.Length >= 2 &&
        char.IsAsciiLetter(value[0]) &&
        value[1] == ':';

    private static bool HasNtfsAds(string value)
    {
        var cleaned = value.Trim().Trim('"');
        var rest = HasDrivePrefix(cleaned) ? cleaned[2..] : cleaned;
        return rest.Contains(':', StringComparison.Ordinal);
    }

    private static bool HasAmbiguousWin32Component(string value)
    {
        var unquoted = value.Length >= 2 && value[0] == '"' && value[^1] == '"'
            ? value[1..^1]
            : value;
        var stripped = value.Trim().Trim('"');

        return CandidateHasAmbiguousComponent(unquoted) ||
               (!string.Equals(stripped, unquoted, StringComparison.Ordinal) && CandidateHasAmbiguousComponent(stripped));
    }

    private static bool CandidateHasAmbiguousComponent(string candidate)
    {
        string[] parts;
        if (IsUncPath(candidate))
        {
            parts = candidate.Replace('/', '\\').TrimStart('\\').Split('\\');
        }
        else
        {
            var rest = HasDrivePrefix(candidate) ? candidate[2..] : candidate;
            parts = rest.Split(new[] { '\\', '/' });
        }

        foreach (var part in parts)
        {
            if (part.Length > 0 &&
                !string.Equals(part, ".", StringComparison.Ordinal) &&
                !string.Equals(part, "..", StringComparison.Ordinal) &&
                (part.EndsWith(' ') || part.EndsWith('.')))
            {
                return true;
            }
        }

        return false;
    }

    private static string NormalizeConfiguredRoot(string value, string settingName)
    {
        var root = NormalizeAbsolute(value, settingName);
        if (!Directory.Exists(root))
        {
            throw new InvalidOperationException($"{settingName} contains a directory that does not exist.");
        }

        return root;
    }

    private static string ResolveExistingLinks(string fullPath)
    {
        var root = Path.GetPathRoot(fullPath) ?? throw new InvalidOperationException("Path root is unavailable.");
        var parts = fullPath[root.Length..]
            .Split(new[] { Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar },
                StringSplitOptions.RemoveEmptyEntries);
        var current = root;

        for (var index = 0; index < parts.Length; index++)
        {
            var candidate = Path.Combine(current, parts[index]);
            FileSystemInfo? info = Directory.Exists(candidate)
                ? new DirectoryInfo(candidate)
                : File.Exists(candidate)
                    ? new FileInfo(candidate)
                    : null;
            if (info is null)
            {
                current = Path.Combine(current, Path.Combine(parts[index..]));
                break;
            }

            if ((info.Attributes & FileAttributes.ReparsePoint) != 0)
            {
                current = info.ResolveLinkTarget(returnFinalTarget: true)?.FullName ?? candidate;
            }
            else
            {
                current = candidate;
            }
        }

        return Path.GetFullPath(current);
    }

    private static void RequireUnderAnyRoot(
        string path,
        IReadOnlyList<string> roots,
        string label,
        string settingName)
    {
        if (roots.Any(root => IsUnderRoot(path, root)))
        {
            return;
        }

        throw new ApiException(403, "path_outside_allowed_roots", $"{label} must be under {settingName}.");
    }

    private static bool IsUnderRoot(string path, string root)
    {
        var relative = Path.GetRelativePath(root, path);
        return !Path.IsPathRooted(relative) &&
               !string.Equals(relative, "..", StringComparison.Ordinal) &&
               !relative.StartsWith(".." + Path.DirectorySeparatorChar, StringComparison.Ordinal) &&
               !relative.StartsWith(".." + Path.AltDirectorySeparatorChar, StringComparison.Ordinal);
    }

    private static bool ContainsExternalConnectionFile(string path) =>
        path.Split(new[] { Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar },
                StringSplitOptions.RemoveEmptyEntries)
            .Any(part => part.EndsWith(".sde", StringComparison.OrdinalIgnoreCase) ||
                         part.EndsWith(".ags", StringComparison.OrdinalIgnoreCase));
}
