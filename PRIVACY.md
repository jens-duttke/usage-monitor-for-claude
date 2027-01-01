# Privacy Policy

**Usage Monitor for Claude** is a local desktop application that monitors your Claude API usage.
It runs on Windows and Linux.

## Data Collection

This application does **not** collect, store, or transmit any personal data.

## Network Communication

The application communicates exclusively with `api.anthropic.com` to retrieve your current API usage
data and, when extra usage is enabled for your account, your prepaid credit balance while the detail
popup is open. No other network connections are made.

The [MCP server](docs/mcp-server.md) lets Claude Code and Claude Desktop read your usage percentages and
reset times. It is off unless you turn it on with the `mcp_server` setting. Claude starts the application
a second time with `--mcp`, and that process asks the running application over a channel of the
operating system that only your own user account can open: a named pipe on Windows, a socket file on
Linux (listed below). The application opens that channel only while the setting is on. The tool does
not return your token, email address or account name. Whatever Claude reads becomes part of your
conversation with Claude.

The server certificate is verified against the Windows certificate store, the same store your browser
uses. A proxy that your organization has installed with its own root certificate can therefore inspect
this connection, as it does in the browser. Windows performs this check itself, as it does for any other
application, and may download a missing certificate authority certificate in the process.

## Credentials

The application reads your existing Claude OAuth token from the local Claude CLI configuration file
(`~/.claude/.credentials.json`, the same path on both platforms). This token is:

- Used solely in HTTP Authorization headers to authenticate with the Anthropic API
- Never logged, stored elsewhere, copied, or transmitted to any third party

## Local Storage

All usage data is kept in memory only and discarded when the application closes. An optional
settings file (`usage-monitor-settings.json`) is read-only. The complete list of what the
application changes on your system follows - there is nothing else.

**On Windows** no files are written at all. Up to three values are written to the registry, both under
`HKEY_CURRENT_USER`:

- `Software\Classes\AppUserModelId\JensDuttke.UsageMonitorForClaude` - the display name and icon
  shown in the header of the application's notifications. Re-registered on every start.
- `Software\Microsoft\Windows\CurrentVersion\Run` - the autostart entry. Written only when you
  enable autostart from the tray menu, removed when you disable it again.
- `Software\UsageMonitorForClaude`, value `ForecastChart` - whether the forecast chart is on. Written
  only when you turn the chart on or off in the tray menu, removed when your choice matches the
  settings file again.

**On Linux** the registry has no equivalent, so the same concerns need files:

- `~/.config/autostart/usage-monitor-for-claude.desktop` - the autostart entry. Written only when
  you enable autostart from the tray menu, removed when you disable it again.
- `~/.config/usage-monitor-for-claude/forecast-chart` - whether the forecast chart is on. Written only
  when you turn the chart on or off in the tray menu, removed when your choice matches the settings
  file again.
- `$XDG_RUNTIME_DIR/usage-monitor-for-claude.lock` - a lock file that prevents a second instance
  from running. It holds the process id and version, is created with owner-only permissions
  (`0600`), and lives in the session's runtime directory, which the system clears at logout.
- `$XDG_RUNTIME_DIR/usage-monitor-for-claude-mcp.sock` - the socket of the MCP server, with
  owner-only permissions (`0600`). Created only when the application starts with the `mcp_server`
  setting on. It stays in the runtime directory after the application quits, until the next start
  with the setting on replaces it or the system clears the directory at logout.

Monitoring a second Claude account (`--config-dir`) adds a suffix to those names, so each account
gets its own entry.

## Claude Code Installation

When the OAuth token has expired, the application runs `claude update` so that the Claude Code CLI
renews the token in its own credentials file. As a side effect of that command, a newer Claude Code
version may be installed. No other software on your system is modified.

## Third-Party Services

The application does not integrate with any analytics, tracking, advertising, or telemetry services.

## Contact

For questions about this privacy policy, please open an issue at
https://github.com/jens-duttke/usage-monitor-for-claude/issues
