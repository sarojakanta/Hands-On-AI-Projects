# Historical Case 2026-017: Shared-Device Mule Ring

*Fictional historical case created for this proof of concept. Restricted to administrators and fraud analysts.*

## Summary
Four customer accounts received payments from five unrelated customers over ten days and forwarded about 90 percent of each payment to one overseas trading company. All four accounts were operated from the same device.

## How it was found
A pass-through rule alert on one onward transfer led the analyst to the shared device. Graph analysis showed the four accounts and a single collector payee.

## Outcome
Blocking of the collector payee and holds on the four accounts were approved by a second analyst. Three victims confirmed they had been told to pay "invoices" by a fake supplier.

## Lessons learned
- Shared devices across customers were the strongest early signal.
- Reviewing transactions one by one missed the pattern; a network view found it within an hour.
- Contacting victims early helped recover part of the funds.
