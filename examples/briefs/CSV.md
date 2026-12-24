# Export a list as CSV

People who keep their books elsewhere copy our lists by hand today. Afterwards they press "Export" above a list and get a file that
opens in a spreadsheet as it is.

## Acceptance criteria

- The "Export" button above each list saves what the list shows: the same filters, order and columns. (Test: filter, sort, export,
  compare the rows.)
- The file opens in Excel and in LibreOffice with accents, line breaks, quotes and leading zeros intact. (Test with the rows in
  `tests/data/awkward.json`.)
- 50,000 rows take less than five seconds, and the window stays usable meanwhile. (Measure it, and write the number down.)
- When the file cannot be written, the user reads why, and nothing half-written is left behind.

## Where to look

- `src/export/`: the JSON export works. Use its dialog, and change it so that a second format fits in.
- `docs/decisions/0012-dates.md`: how dates are written in files.

## Not part of this

- PDF (that is lane PDF, which builds on your dialog) and any import.
