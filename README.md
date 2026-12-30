# CiscoPhoneMigration

Cisco IP Phone 7800/8800 firmware conversion workbench: **Enterprise → MPP** and **MPP → Enterprise**.
Python 3 + Tkinter, standard library only. Start with `run_app.bat`.

## What it does
- **TFTP server** (blksize/tsize/timeout, >32 MB files) and **HTTP server** that serve firmware, licenses and generated config files.
- **DHCP server** with options 3/6/15/66/150/159/160. By default it answers only Cisco phones (vendor class "Cisco" or MAC already in the list).
- **Firmware store**: import the `cmterm-…zip` bundles; the tool picks the right load for each model family (or you choose one).
- **License store**: import Cisco's migration license zip (one `<MAC>.lic` per phone). E2M licenses are served as `<MAC>.lic`, M2E licenses as `<MAC>_M2E.lic`.
- **Config files** generated per phone from editable templates:
  - `SEP<MAC>.cnf.xml` (Enterprise phones), with `loadInformation` set to the MPP transition load
  - `mpp/<mac>.xml` MPP profile, with `Upgrade_Rule` pointing to the Enterprise load and the transition rule pointing to `$MAU_M2E.lic`
  - **Export files…** writes them all, plus the licenses, to a folder for use on a CUCM TFTP server
- **Phones list** with live status from DHCP/TFTP/HTTP requests ("Running MPP - converted" / "Running Enterprise - converted"), readiness checks, CSV import and report export.
- For MPP phones: **Push resync** and **Push upgrade** through the phone web UI (`/admin/resync?`, `/admin/upgrade?`), and **Detect tag names** (reads the phone's provisioning parameter names).

## Data
Everything is stored under `data\`: `firmware\`, `licenses\E2M|M2E\`, `templates\`, `extra\` (any file here is also served), and the `settings/phones/leases.json` files.

## Notes
- Use it on an isolated switch or a staging VLAN.
- Allow UDP 67/69 and TCP 80 through Windows Firewall. The Servers tab shows the commands.
- Reference: Cisco guide *Convert Cisco 7800 and 8800 series IP phones between Enterprise and MPP Firmware* (c07-742786).
- The 8821 and 8831 can't be converted. Licenses are node-locked to the phone's MAC.

## Licence
Copyright (c) 2026 Nithin Eluvathingal. Released under the GNU General Public License v3.0 (GPL-3.0), see [LICENSE](LICENSE).
Cisco firmware and migration licenses are obtained from Cisco and remain subject to Cisco's own terms.
