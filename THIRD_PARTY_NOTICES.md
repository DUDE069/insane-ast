# Third-Party Notices

INSANE Assistant's `desktop_automation/` package adapts architectural patterns
from the following MIT-licensed open-source projects. No third-party GUI or
branding assets are bundled, and dependencies are loaded lazily.

## OpenSky
- Project: OpenSky (`https://github.com/Abhishek764/opensky`)
- License: MIT License
- Adapted patterns:
  - Windows UI Automation element reading with a cached subtree request
    (`desktop_automation/ui_reader.py`).
  - Screen capture plus `changed_share` / settle detection
    (`desktop_automation/screen_capture.py`).
  - Risk classification and confirmation review concept
    (`desktop_automation/safety.py`).
  - Double-Esc emergency stop concept (`desktop_automation/kill_switch.py`).
  - Execution modes and stop-event loop structure (`desktop_automation/engine.py`).

## Freefall
- Project: Freefall (`https://github.com/walidboulanouar/freefall`)
- License: MIT License
- Adapted patterns:
  - Lazy module loading for heavy optional dependencies.
  - Dry-Run / Guide / Drive separation and safe action execution controller.
  - Decoupled local bridge / status reporting architecture.

Both projects are distributed under the MIT License. Their original copyright
and license terms remain with their respective authors.
