# Changelog

## 1.0.1 - 2026-12-24

- The export no longer gives the wrong line number for a passage that appears more than once in the document. It used the first match; it now leaves the line number out (both programs).

## 1.0.0 - 2026-12-23 - First public version

Fixes in this version (both the Python and the Rust program unless noted):

- A markdown file can no longer run scripts inside the app. Script tags, event handler attributes, frames, forms and `javascript:` links in a document are removed before it is shown.
- A link in a document can no longer start a program or script on your computer. Only documents, pictures and data files are handed to the system.
- Links and pictures that point to a network share are blocked, so opening a document does not contact another machine.
- Relative links that contain `%20`, `#` or `?` now open the right file.
- A summary or comment typed just before opening another file is no longer lost.
- A review file that could not be read when the document opened is now copied aside before the first save instead of being overwritten.
- Pictures written with single-quoted HTML attributes, or with `&amp;` in the file name, now load.
- A Mermaid example shown inside another code block is no longer treated as a diagram.
- Highlighted text is readable in the dark theme, and label colours have dark-theme versions.
- The interface uses neutral greys with readable contrast. Highlight colours are unchanged.
