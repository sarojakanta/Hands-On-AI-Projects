# Money Mule Network Playbook

*Synthbank internal playbook. Fictional content created for this proof of concept; it is not real regulatory guidance.*

## What a mule network looks like
- Several victims pay into accounts held at our bank (the mule accounts), often described as invoice payments.
- Each mule account forwards most of the money (typically 85 to 95 percent) within hours.
- The onward transfers go to one shared collector account, frequently abroad.
- Mule accounts are often operated from one shared device or IP address.

## Detection steps
1. Start from the alerted transfer and list incoming and outgoing payments on the receiving account.
2. Check the pass-through ratio: money sent out divided by money received in the previous 6 hours.
3. Look for other customers using the same device or IP address.
4. Follow onward payments to find a common collector payee.

## Actions
- Open one investigation case for the whole network rather than one per transaction.
- Propose blocking the collector payee and holding outgoing transfers from the mule accounts, through the approval queue.
- Contact victims using their known contact details to confirm the payments were not intended.
- Escalate to compliance (see the Compliance Escalation policy).
