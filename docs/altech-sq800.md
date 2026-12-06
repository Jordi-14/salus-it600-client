# Altech SQ800 controllers

`ALTHRSQ800WRF` room controllers use `sTherS` for system mode and heating/cooling
setpoints, and `sComm` for hold/preset commands. The generic `sIT600TH` write
format is rejected even though discovery and temperature readings work.

The model gate is specific to ALTHRSQ800WRF and does not classify it as an
FC600. The parser shares the thermostat-section handling, allowing an absent
fan section. Fan controls require an actually reported, recognized fan mode.

Mode Off writes hold 7. A heat/cool/auto request made while in standby writes
the numeric system mode and hold 2 together. Active mode changes preserve the
existing schedule or Eco hold. A caller can restore a desired preset after
leaving standby; the HA integration uses this to remember the previous preset.

The diagnostics in [integration #76](https://github.com/Jordi-14/homeassistant_salus/issues/76)
show two standby targets of 4.5 °C with normal 19–31 °C limits. The client keeps
the reported value, but validates normal temperature commands against the
reported limits. It does not infer a lower adjustable range from standby.

Command-family evidence comes from @awfvantets' hardware-tested
[upstream PR #55](https://github.com/epoplavskis/pyit600/pull/55). The regression
fixtures use anonymized diagnostic values from #76 in a synthetic section
layout; they are not raw captures. Validation on the reporter's current
UG800/ALTHCU800 installation is pending a beta test.
