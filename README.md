# Protokoll - Log File Tracker and Reader

A desktop application for managing and viewing log files across different projects. This application allows you to:

- Create and manage multiple log trackers for different projects
- Automatically track and display log files from specified directories
- View and search through log files with syntax highlighting
- Remember your last viewed log files between sessions
- Organize logs by project

## Features

- Cross-platform support (Windows, macOS, Linux)
- Modern GUI interface with dark theme
- Automatic log file discovery and tracking
- Project-based log organization
- Advanced log viewing and searching capabilities
- Optional log analysis with a language model, local or hosted
- Optional MCP server, so AI assistants can find and read the logs you share
- Persistent session state (remembers last selected tracker and log file)

## Installation

1. Ensure you have Python 3.8+ installed
2. Install the required dependencies:
   ```
   pip install -r requirements.txt
   ```
3. Run the application:
   ```
   python run.py
   ```

## Building an executable

`build_exe.py` builds a single executable with [Nuitka](https://nuitka.net):
`dist/Protokoll.exe` on Windows, `dist/Protokoll` on macOS and Linux. It runs
on a machine without Python and uses the same settings, trackers and keys as
`python run.py`.

1. Use Python 3.11 and a C compiler (Visual Studio Build Tools on Windows,
   or let Nuitka download MinGW; Xcode Command Line Tools on macOS).
2. Build:
   ```
   python build_exe.py
   ```
   The script creates its own `.venv-build` from `requirements-build.txt`,
   compiles, copies the result to `dist/` and runs it once with
   `--smoke-test` in a scratch environment. Add `--with-oqs` for quantum-safe
   (OQS) key encapsulation; a build without it cannot read data encrypted with
   OQS keys. The log of each build is in `build/logs/`.

   Before compressing the executable, the build waits for enough free memory
   (`--min-free-memory=<GiB>` sets the amount; 0 turns the wait off). The wait
   needs [app-release](https://github.com/tomhallmain/release-tools) installed,
   which ships the plugin that does it; without it the build warns and doesn't
   wait.
3. Publish it as a GitHub release with
   [app-release](https://github.com/tomhallmain/release-tools), a separate tool
   installed with pipx:
   ```
   app-release <checkout>
   ```
   See its README for the options.

Where the executable keeps its files:

- Settings and trackers: `~/.protokoll` (as when run from source).
- Its unpacked runtime: `~/.protokoll/unpacked/protokoll-<build id>`. The first
  start of a new build unpacks it; that start also removes older builds'
  folders.
- Its own logs, and `faults.log` for native crashes: `%APPDATA%\protokoll\logs`
  on Windows, `~/.local/share/protokoll/logs` elsewhere. The first lines of
  each log name the version and build.

The build records the path of the checkout it was built from, which anyone
with the executable can read; a build warns at startup when that checkout has
moved on since.

## Encrypted state

Tracker definitions, the tracked log directories and the last-used tracker are
encrypted at rest. The keys for them are backed up automatically to an external
drive (set `PROTOKOLL_KEY_BACKUP_DIR` to choose where). Run
`python scripts/key_material.py` to check that backup's state, or `backup` to
take one by hand.

## Log analysis with a language model

Off by default. **LLM > LLM Settings...** in the search bar enables it and tests the
connection:

- **Ollama** (default): install it and pull a model. *Context size* sets how much of a
  log fits; a larger one needs more graphics memory.
- **OpenAI-compatible**: Basalt, llama.cpp, LM Studio, vLLM or a hosted service. Give
  the URL including `/v1`. The server sets its own context size, so choose *Log excerpt
  (characters)* to suit it: allow about three characters per token and leave room for
  the conversation and the answer.
- **Anthropic**: hosted and paid; needs an API key and a model name.

The same menu then opens a conversation about the selected file, all files of the
tracker, the text selected in the viewer, or the search results on screen. A log too
long for the excerpt is condensed first: entries are counted per level, similar errors
are grouped, across files too, and the last entries are added. The model sees that
excerpt and nothing else, so check its conclusions against the log.

**Privacy.** Nothing is sent before you ask a question, and *Show Sent Text* shows what
went out with the last one. For a server on another machine, recognizable credentials
are masked, which does not catch every one, and the app asks before sending text from an
encrypted log. Conversations are kept in memory only.

**Cost.** Hosted services charge per request, by its length. *Requests per day* limits
the requests to servers on other machines.

The API key is kept in the encrypted key store. Storing one also triggers the automatic
backup described above.

## MCP server for AI assistants

An MCP client, such as a coding agent, can list, read and search the logs of the
trackers you share with it. The server reads only: it changes no tracker, log or
setting. It runs from a source checkout, not from the built executable.

1. With Python 3.11 or later, install the requirements:
   ```
   python -m pip install -r requirements-mcp.txt
   ```
2. Edit each tracker to share and choose its **Access for AI assistants (MCP)**: plain
   logs only, or encrypted ones too. The default is no access. The server applies a
   change from its next call on.
3. Add the server to the client, with absolute paths. Many clients use this form:
   ```json
   {
     "mcpServers": {
       "protokoll": {
         "command": "/path/to/python",
         "args": ["/path/to/protokoll/run.py", "--mcp"]
       }
     }
   }
   ```

`python scripts/check_mcp_server.py` tests the server with data of its own.

The tools are `list_trackers`, `list_log_files`, `log_overview`, `read_log` and
`search_logs`. An overview groups similar errors and warnings in one log or across all of
a tracker's; of a large file it covers the last 10 MB. The tools offer files ending in `.log`, `.txt`, `.out`, `.err`, `.trace` or `.dump`, compressed or
encrypted ones included, inside the tracker's directories.

**Privacy.** The server opens no network port, but the client passes what it reads to its
model, which can be a hosted service. With encrypted logs shared, that includes their
decrypted text. Recognizable credentials are masked, which does not catch every one.

## Usage

1. Create a new Tracker for your project
2. Add log directories to track (the application will automatically find and display log files)
3. Select a tracker to view its log files
4. Use the search feature to find specific log entries
5. The application will remember your last selected tracker and log file 
