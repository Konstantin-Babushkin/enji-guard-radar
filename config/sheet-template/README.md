# Settings sheet template

Importable starting point for the radar's Google Sheet settings. The setup, the rules for cell
values and what the sheet may set are in `docs/deploy.md`, "Settings from a Google Sheet".

- `globals.csv`: tab `globals`, columns `key,value`. Every key the sheet may set, with its
  default from `config/radar.example.yaml`. An empty value means "not set here": the YAML value
  (or the default) applies. List values go in one cell, comma-separated.
- `projects.csv`: tab `projects`, one row per Guard project id. The example row is a placeholder:
  replace its `project_id` with a real Guard project id, or delete it.

## Use it

1. Create a Google Sheet.
2. Import each CSV as its own tab (File, Import, "Insert new sheet(s)") and name the tabs exactly
   `globals` and `projects`.
3. Share the sheet with the service account's e-mail address as **Viewer**.
4. In `radar.yaml` set `sheet.enabled: true` and `sheet.spreadsheet_id` (the id in the sheet's
   address). Put the service account key in the env file as `GOOGLE_SERVICE_ACCOUNT_JSON`.
5. Run `enji-guard-radar doctor` and check the `settings sheet` line.

`tests/test_sheet_template.py` keeps these files in step with the config models.
