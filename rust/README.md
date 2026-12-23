# MD Review (Rust)

A Rust build of MD Review, the markdown review tool described in the [main README](../README.md). It is for people who want one program with no Python; it shows the same page and reads and writes the same `.review.json` files.

How to review a document (selecting, commenting, exporting, keys) is the same as in the main README.

## Requirements

- Windows 10 or 11 with the Microsoft Edge WebView2 Runtime.
- To build: Rust from https://rustup.rs (default MSVC toolchain) and the Visual Studio Build Tools with **Desktop development with C++**. The portable parts were built with Rust 1.97.
- An internet connection for the first build, to download the libraries.

## Build and install

1. Install the Build Tools and then Rust from the links above.
2. Open a new PowerShell window.
3. From the repository folder run:

   ```powershell
   cd rust
   cargo build --release
   ```

4. The program is `rust\target\release\mdreview.exe`. Copy it wherever you want to keep it.

## Run

```powershell
.\mdreview.exe                       # window with an Open button
.\mdreview.exe C:\docs\spec.md       # open a file
.\mdreview.exe --debug               # with developer tools
.\mdreview.exe --selftest | Out-Host # run the built-in checks
```

The program is a windowed app, so a terminal only waits for it when the output is piped, which is what `| Out-Host` does.

`--selftest` also writes `mdreview-selftest.log` next to the program (or in the temporary folder if that is not writable). It adds its temporary test files to your recent list.

## Diagrams

`mermaid.min.js` is not included. The program looks next to the `.exe`, then in a `vendor` folder next to it, then in `%USERPROFILE%\.mdreview\vendor\`. If it is missing, it downloads the latest version 11 from `cdn.jsdelivr.net` into the last of those, without checking it against a known fingerprint.

## Differences from the Python version

- **Markdown engine.** `pulldown-cmark` (CommonMark) replaces Python-Markdown:
  - A list nested with 2 spaces nests. Python-Markdown needs 4.
  - A backslash at the end of a line is a line break.
  - `~~text~~` is strikethrough and `- [ ]` is a task list.
  - Footnotes have no back-link.
  - A `|` inside inline code in a table cell splits the cell. Write `\|`.
- **Code colours** come from `syntect` and follow the dark theme.
- **Closing the window** saves pending changes first.
- Review files, exports, settings, and what the program writes are the same as in the main README.

## Known limitations

- Windows only. On Linux the core and `--selftest` build and run, but there is no window.
- The latest changes were not built or run on Windows. The window code is unchanged; test it after building.

## Troubleshooting

| Problem | What to do |
|---|---|
| `cargo` is not recognised | Open a new PowerShell window after installing Rust |
| `link.exe` not found | Install the Visual Studio Build Tools with **Desktop development with C++** |
| The window never appears | Install the WebView2 Runtime |
| Diagrams show as boxes | Put `mermaid.min.js` next to `mdreview.exe` |

## Layout

| File | Purpose |
|---|---|
| `src/core.rs` | Markdown rendering, diagrams, pictures, review model, exports |
| `src/api.rs` | The methods the page calls |
| `src/gui.rs` | Window, WebView2, dialogs |
| `src/selftest.rs` | `--selftest` checks |
| `assets/` | The page, a copy of the one in `mdreview.py`, plus `bridge.js`. Keep them in step |

## License

MIT. See [LICENSE](../LICENSE).
