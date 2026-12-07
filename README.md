# Novator Print Agent

The agent for two Odoo apps by Novator Technologies, Odoo 13.0 to 20.0:

- **Direct Print** (`novator_direct_print`): shows the computer's printers in Odoo and prints the jobs Odoo sends, PDF documents and raw ZPL labels.
- **Pakistan Tax Secure Backup** (`novator_pk_tax_relay`): when your Odoo server cannot reach FBR, PRA, SRB or KPRA, the agent reports the sale or invoice from the shop's internet connection and sends the authority's answer back to Odoo.

One install can do both. The source is here for you to check.

## What the secure backup does, and does not do
- It talks to your own Odoo (HTTPS) and, for each job Odoo hands it, to the tax authority's address in that job. Nothing else.
- The authority's token comes from Odoo with each job and is kept in memory for that one request. It is never written to disk or to the log.
- A local journal (`relay_journal.sqlite3`, no credentials) records each request before it goes out. If the computer stops mid-request, the sale is reported to Odoo as "no answer" and never sent again; if the authority could not even be reached, the sale goes back to Odoo's queue.
- The till wakes the agent on `127.0.0.1:8737` only. Requests from any web page other than your Odoo are refused. Add more addresses of the same Odoo with `allowed_origins = https://second.example.com` in the `[relay]` section.

## Windows
1. Download `NovatorPrintAgentSetup.exe` from the [latest release](https://github.com/novatorapps/novator-print-agent/releases/latest).
2. In Odoo, **Connect Agent** and copy the Odoo URL and the token:
   - Direct Print: Direct Print > Configuration > Print Agents > New > Connect Agent (token `nvp_...`).
   - Secure backup: Accounting > Pakistan Tax > Novator Agents > New > Connect Agent (token `nvr_...`).
3. Run the installer and paste them (one token or both). The agent starts right away and with every Windows sign-in.

Silent install: `NovatorPrintAgentSetup.exe /VERYSILENT /URL=https://erp.example.com [/TOKEN=nvp_...] [/RELAYTOKEN=nvr_...] [/DB=database]`
Configuration and log: `C:\ProgramData\Novator Print Agent\`

## Linux and macOS
```
python3 novator_print_agent.py setup        # Direct Print: paste the Odoo URL and token
python3 novator_print_agent.py relay-setup  # secure backup: paste the Odoo URL and token
python3 novator_print_agent.py run          # or as a service: linux/novator-print-agent.service
python3 novator_print_agent.py printers     # list the printers the agent can see
```
Printing goes through CUPS. Label printers on the network can be added without a driver in the `[network_printers]` section of the configuration file: `Zebra Dock = 192.168.1.50:9100`.

## License
Licensed to buyers of Direct Print and of Pakistan Tax Secure Backup under the Odoo Proprietary License v1.0. Support: support@novator.co
