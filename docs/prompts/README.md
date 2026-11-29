# Prompt references

These files are optional text references for platform prompt configuration.
They are not loaded from this directory at runtime. Runtime role defaults are
defined in [`apps/api/src/app/services/system_role_defaults/`](../../apps/api/src/app/services/system_role_defaults/);
role configuration is persisted in the database. Platform operation-rule
defaults are defined in
[`platform_settings_defaults.py`](../../apps/api/src/app/services/platform_settings_defaults.py).

Structured response schemas are derived from Pydantic models. Editing prompt
text does not change those schemas; update the owning model and contract
documentation when the structured interface changes. Treat the examples here
as editable guidance and compare them with the active role before applying an
override.
