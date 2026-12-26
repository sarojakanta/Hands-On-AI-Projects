# Account Takeover Response Procedure

*Synthbank internal procedure. Fictional content created for this proof of concept; it is not real regulatory guidance.*

## Indicators
Account takeover is suspected when several of these occur together:
- three or more failed logins within an hour, followed by a successful login;
- a login or transaction from a device or IP address never seen for the customer;
- a new payee added shortly after login and paid within the same session;
- activity from a country the customer has never used, often at night.

## Immediate actions
1. Treat the session as compromised until the customer is reached through a known contact channel.
2. Propose a temporary hold on outgoing transfers through the approval queue. Do not apply holds directly.
3. Do not use contact details that were changed in the last 30 days to verify the customer.

## Customer verification
Call the customer on the phone number held before the suspicious activity. Ask them to confirm recent logins, new payees and the transfers under review. Never ask for passwords, one-time codes or full card numbers.

## Recovery
After the customer confirms the takeover: propose blocking the new payees, reset online banking credentials, and open an investigation case linking all affected transactions.

## Evidence to keep
Login events, device identifiers, IP addresses, payee creation times and the alert explanation must be attached to the investigation case.
