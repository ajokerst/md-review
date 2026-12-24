# MD Review

MD Review opens a markdown file in a reading view where you select text and attach comments, suggested replacements and deletion requests to it. It is for people who review specs, notes or other markdown documents and want to hand the feedback to a colleague or an AI assistant as one structured file.

It never writes to your markdown file. The review is saved in a separate file beside it.

![A document with highlighted passages and the comments about them on the right](docs/screenshots/window.png)

*Both versions show this page.*

## Download

1. Open [Releases](https://github.com/ajokerst/md-review/releases/latest) and download `md-review-windows.zip`.
2. Right-click the file, click **Extract All**, click **Extract**.
3. In the `mdreview` folder, double-click `mdreview.exe`.

The program is not code-signed, so Windows may show "Windows protected your PC". Click **More info**, then **Run anyway**, only if you downloaded it from this page. This is the Rust version: one program that needs neither Python nor an installer.

## Which version to use

There are two programs in this repository. They show the same page and read and write the same review files, so you can switch between them.

| | Python (`mdreview.py`) | Rust (`rust/`) |
|---|---|---|
| You need | Python 3.9 or newer and pip packages | Nothing if you use the download; a Rust toolchain to build it yourself |
| How you run it | `python mdreview.py file.md` | `mdreview.exe file.md` |
| Markdown engine | Python-Markdown | pulldown-cmark (a few documents render differently) |
| Code colours in dark theme | Stay light | Follow the theme |
| Closing the window | An edit made in the last second or so can be lost | Pending changes are saved first |

Use the Python version if you already have Python and want to run or change it directly. Use the Rust version if you want a single program with no Python. Details of the differences are in [rust/README.md](rust/README.md).

## Requirements

- Windows 10 or 11.
- Microsoft Edge WebView2 Runtime. It is included with Windows 11 and current Windows 10. If the window never appears, install the Evergreen WebView2 Runtime from Microsoft.
- Python version: Python 3.9 or newer, plus `pywebview`, `markdown` and `pygments`. Without `markdown` the document shows as raw text; without `pygments` code has no colours.
- Rust version: see [rust/README.md](rust/README.md).

## Install (Python version)

1. Install Python from https://www.python.org/downloads/. In the installer, tick **Add python.exe to PATH**.
2. Download or clone this repository into a folder, for example `C:\tools\md-review`.
3. Open PowerShell. Press the Windows key, type `PowerShell`, press Enter.
4. Run:

   ```powershell
   cd C:\tools\md-review
   python -m pip install -r requirements.txt
   python mdreview.py --selftest
   ```

   The last command runs checks without opening a window. It should end by saying all checks passed.

### Diagrams (Mermaid)

Mermaid is not included. The first time a document with a diagram needs it, the app downloads `mermaid.min.js` (latest version 11) from `cdn.jsdelivr.net` and keeps it in `%USERPROFILE%\.mdreview\vendor\`. The download is not checked against a known fingerprint. To supply the file yourself, for example for a computer with no internet access, run this in the folder that holds `mdreview.py`:

```powershell
Invoke-WebRequest https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js -OutFile mermaid.min.js
```

The app looks next to the program, then in a `vendor` folder next to it, then in `%USERPROFILE%\.mdreview\vendor\`. Without the file, diagrams appear as a labelled box with a **Source** button.

## Use it

### Open a document

```powershell
python mdreview.py                      # window opens; click "Open a markdown file"
python mdreview.py C:\docs\spec.md      # opens that file
python mdreview.py --debug              # also opens the developer tools
python mdreview.py --selftest           # checks only, no window
```

Inside the window you can also click **Open** (Ctrl+O) or pick a file from the recent list at the bottom of the left panel.

| Option | Meaning |
|---|---|
| `file` | Markdown file to open (optional) |
| `--selftest` | Run the built-in checks and exit |
| `--debug` | Open the web view's developer tools |

To open files from any folder, save this as `mdreview.bat` in a folder on your PATH, with your own path to the program:

```bat
@echo off
python "C:\tools\md-review\mdreview.py" %*
```

### Add a comment

1. Drag the mouse over the text you want to comment on.
2. Right-click the selection, or press **Ctrl+M**.
3. Choose the type from the menu.
4. Type your comment. For a suggested replacement, also type the new text in the second box.
5. Optionally click one or more labels: question, bug, clarity, reword, fact-check, missing, nit, blocker.
6. Press **Ctrl+Enter** or click **Save**.

| Type | Highlight |
|---|---|
| Comment | yellow |
| Question | purple |
| Suggested replacement | blue |
| Mark for deletion | red, struck through |
| Looks good | green |

To comment on a whole diagram or picture, move the mouse over it and click **Comment** in its top-right corner.

### Work with comments

- The right panel lists them. Click a highlight to select its card; click **Jump** on a card to scroll to the text.
- Each card lets you reply, resolve or reopen, edit and delete.
- **Open / All / Resolved** filter the list.
- Under **General feedback & summary**, type a note about the whole document and press Ctrl+Enter (or click **Add**). The **Summary** box takes one short paragraph.
- The list at the top of the panel records a decision: No decision recorded, Request changes, Approve with notes, or Approve.

### Read diagrams and pictures

Move the mouse over one and click the magnifying glass, or double-click it, to open it full screen. Scroll to zoom, drag to pan, double-click to fit. **Source** shows a diagram's Mermaid code. Esc closes.

### Send the review to someone

- **Copy MD** puts the review on the clipboard as markdown.
- **Export MD** asks where to save it; the suggested name is `<file>.export.md`.
- **Export JSON** saves a structured version with source line numbers; the suggested name is `<file>.export.json`.
- Resolved comments are left out unless you tick **resolved in export**.
- **Print** prints the document followed by a numbered list of review notes.

Each item in the export carries the quoted text and a line number. A comment on a diagram includes the diagram's source.

### Keyboard

| Key | Action |
|---|---|
| Ctrl+O | Open |
| Ctrl+S | Save now |
| Ctrl+M | Comment on the selection |
| Ctrl+F | Find in the document (type at least two characters) |
| Ctrl+P | Print |
| Ctrl+= / Ctrl+- / Ctrl+0 | Zoom in, zoom out, reset |
| Ctrl+mouse wheel | Zoom |
| Ctrl+Enter | Save the open comment |
| Esc | Close the enlarged view, menu or comment box |

In the enlarged view: scroll or Ctrl+= / Ctrl+- zooms, drag pans, double-click, F or Ctrl+0 fits.

The toolbar also has **Outline** and **Comments** to hide or show the side panels, and **Dark** to switch theme.

## What it writes, and where

| File | Contents |
|---|---|
| `<document>.review.json` beside the document | Your review. Saved about half a second after each change |
| `<document>.review.json.bad-<time>` | A review file that could not be parsed, set aside and not deleted |
| `<document>.review.json.unread-<time>` | A copy of a review file that could not be read at open, made before saving over it |
| `%USERPROFILE%\.mdreview\settings.json` | Theme, zoom, the 12 most recent files |
| `%USERPROFILE%\.mdreview\vendor\mermaid.min.js` | Downloaded diagram library, if needed |
| Export files | Only where you choose to save them |

Short-lived `.tmp` files are used while saving.

## Permissions and safety

- No administrator rights and no accounts are needed. It needs read access to the document and write access to its folder.
- **Privacy:** review files and exports contain your Windows user name and the full path of the document. Check them before you share them.
- **Network:** the app downloads Mermaid as described above. A picture with an `http` or `https` address in a document is loaded from that server when you open the file. Local pictures are read from disk; pictures over 12 MB and pictures or links on network shares are not loaded.
- **Untrusted documents:** scripts, frames and forms in a document are removed, and links only hand documents, pictures and data files to Windows. This lowers the risk; it is not a guarantee. Treat documents from strangers with care.
- A link to another `.md` file opens it in the app. Web links open in your browser.

## Known limitations

- The built-in checks and the Python version's window were tested on Windows. The Rust version was built there, but its window, the file dialogs and printing were not re-tested in this version.
- The document is read-only. This is a review tool, not an editor.
- You cannot comment on part of a diagram, only the whole diagram.
- Only Mermaid diagrams are drawn. PlantUML, Graphviz and others show as code.
- Overlapping comments show as nested highlights.
- Find skips a match that crosses a formatting boundary (for example into bold text) and stops at 500 matches.
- Very large files are slow, because the whole document is redrawn on each change.
- If the document changed since the last review, comments are re-attached by searching for their quoted text. Any that cannot be found are marked **detached**.
- The Python version's code colours do not follow the dark theme, and an edit made in the last second before closing the window can be lost. Press Ctrl+S first.

## Troubleshooting

| Problem | What to do |
|---|---|
| `python` is not recognised | Reinstall Python with **Add python.exe to PATH** ticked, then open a new PowerShell window |
| The window never appears | Install the WebView2 Runtime |
| The document shows as raw text | `python -m pip install markdown` |
| Code has no colours | `python -m pip install pygments` |
| Diagrams show as boxes | Download `mermaid.min.js` as shown above |
| A yellow bar says the Python bridge has not connected | Wait a few seconds. If it stays, run with `--debug` and read the console |
| A banner says the review file could not be read | Another program (cloud sync, antivirus, backup) may be holding it. Close the document and open it again |

## License

MIT. See [LICENSE](LICENSE).
