# Fraud Alert Triage Procedure

*Synthbank internal procedure. Fictional content created for this proof of concept; it is not real regulatory guidance.*

## Purpose
This procedure tells fraud analysts how to review alerts raised by the fraud detection platform and decide the next step.

## Service levels
- CRITICAL alerts (risk score 80 or above) must be picked up within 30 minutes during business hours.
- HIGH alerts (60 to 79) must be picked up within 4 hours.
- MEDIUM alerts (30 to 59) are reviewed within 2 business days.

## Review steps
1. Read the risk explanation. Note which deterministic rules fired and which model factors contributed most.
2. Compare the transaction with the customer's behaviour profile: usual amounts, hours, countries and devices.
3. Check whether the payee or merchant is new, foreign or classed as high risk.
4. Look for related activity: other transactions in the last 24 hours, shared devices, repeated payees.
5. Record your findings in the alert comment before changing its status.

## Outcomes
- Dismiss the alert when the activity is explained, for example confirmed travel. A comment is mandatory.
- Move the alert to Under Investigation when more evidence is needed.
- Confirm fraud only when the customer denies the activity or the evidence is conclusive.

## Restrictions
Analysts must not block accounts, cards or payees directly from triage. Any blocking or freezing action is proposed to the approval queue and needs a second authorised person to approve it.
