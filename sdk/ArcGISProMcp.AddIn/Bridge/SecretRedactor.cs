using System.Text;
using System.Text.RegularExpressions;

namespace ArcGISProMcp.AddIn.Bridge;

internal static class SecretRedactor
{
    private const string LongKeyToken =
        "authorization|password(?:[_-]?utf8)?|passwd|secret|token|cookie|credential|signature|" +
        "api[_-]?key|access[_-]?key|account[_-]?key|private[_-]?key|subscription[_-]?key";
    private const string ShortKeyToken = "pwd|sig";
    private const string KeyName =
        "(?:[A-Za-z0-9_-]*?(?:" + LongKeyToken + ")|(?:[A-Za-z0-9_-]+[_-])?(?:" + ShortKeyToken + "))";

    private static readonly Regex UrlUserInfoPattern = new(
        "(?i)(\\b[a-z][a-z0-9+.-]*://)[^/@\\s]+@",
        RegexOptions.CultureInvariant | RegexOptions.Compiled);
    private static readonly Regex BearerPattern = new(
        "(?i)\\b(Bearer|Basic)\\s+[A-Za-z0-9._~+\\-/]+=*",
        RegexOptions.CultureInvariant | RegexOptions.Compiled);
    private static readonly Regex NamedSecretPattern = new(
        "(?i)(\"" + KeyName + "\"|'" + KeyName + "'|(?<![A-Za-z0-9_-])" + KeyName + "\\b)\\s*[:=]\\s*" +
        "(?:\"(?:\\\\.|\"\"|[^\"\\\\])*\"|'(?:\\\\.|''|[^'\\\\])*'|[^,;\\s&}\\]]+)",
        RegexOptions.CultureInvariant | RegexOptions.Compiled);
    private static readonly Regex QueryParamPattern = new(
        "([?&])([^=&#\\s]+)=([^&#\\s]*)",
        RegexOptions.CultureInvariant | RegexOptions.Compiled);
    private static readonly Regex SensitiveKeyExactPattern = new(
        "(?i)^(?:" + KeyName + ")$",
        RegexOptions.CultureInvariant | RegexOptions.Compiled);

    private static int HexDigitValue(char ch)
    {
        if (ch >= '0' && ch <= '9')
        {
            return ch - '0';
        }
        if (ch >= 'a' && ch <= 'f')
        {
            return ch - 'a' + 10;
        }
        if (ch >= 'A' && ch <= 'F')
        {
            return ch - 'A' + 10;
        }
        return -1;
    }

    private static string DecodePercentOnce(string value)
    {
        if (!value.Contains('%'))
        {
            return value;
        }

        var bytes = new System.Collections.Generic.List<byte>(value.Length);
        var builder = new StringBuilder(value.Length);
        for (var i = 0; i < value.Length; i++)
        {
            if (value[i] == '%' && i + 2 < value.Length)
            {
                var hi = HexDigitValue(value[i + 1]);
                var lo = HexDigitValue(value[i + 2]);
                if (hi >= 0 && lo >= 0)
                {
                    bytes.Add((byte)((hi << 4) | lo));
                    i += 2;
                    continue;
                }
            }

            if (bytes.Count > 0)
            {
                builder.Append(Encoding.UTF8.GetString(bytes.ToArray()));
                bytes.Clear();
            }
            builder.Append(value[i]);
        }

        if (bytes.Count > 0)
        {
            builder.Append(Encoding.UTF8.GetString(bytes.ToArray()));
        }
        return builder.ToString();
    }

    private static string DecodeQueryKey(string rawKey)
    {
        var decoded = DecodePercentOnce(rawKey);
        if (decoded.Contains('%'))
        {
            decoded = DecodePercentOnce(decoded);
        }
        return decoded;
    }

    private static string RedactQueryMatch(Match match)
    {
        var delimiter = match.Groups[1].Value;
        var rawName = match.Groups[2].Value;
        var decoded = DecodeQueryKey(rawName);
        if (SensitiveKeyExactPattern.IsMatch(rawName) || SensitiveKeyExactPattern.IsMatch(decoded))
        {
            return delimiter + rawName + "=<redacted>";
        }
        return match.Value;
    }

    internal static string? Sanitize(string? value, int maximumLength = 2048)
    {
        if (string.IsNullOrEmpty(value))
        {
            return value;
        }

        var redacted = UrlUserInfoPattern.Replace(value, "$1<redacted>@");
        redacted = BearerPattern.Replace(redacted, "$1 <redacted>");
        redacted = QueryParamPattern.Replace(redacted, RedactQueryMatch);
        redacted = NamedSecretPattern.Replace(redacted, "$1=<redacted>");
        return redacted.Length <= maximumLength ? redacted : redacted[..maximumLength];
    }
}
