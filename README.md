# Novator Print Agent

The print agent for **Direct Print**, the Odoo app by Novator Technologies (Odoo Apps Store: `novator_direct_print`, Odoo 13.0 to 20.0).

It runs on a computer in your network, shows that computer's printers in Odoo and prints the jobs Odoo sends: PDF documents and raw ZPL labels. It only makes outgoing HTTPS requests to your own Odoo. Nothing is sent anywhere else, and the source is here for you to check.

## Windows
1. Download `NovatorPrintAgentSetup.exe` from the [latest release](https://github.com/novatorapps/novator-print-agent/releases/latest).
2. In Odoo: Direct Print > Configuration > Print Agents > New > **Connect Agent**. Copy the Odoo URL and the token.
3. Run the installer and paste them. The agent starts right away and with every Windows sign-in.

Silent install: `NovatorPrintAgentSetup.exe /VERYSILENT /URL=https://erp.example.com /TOKEN=nvp_... [/DB=database]`
Configuration and log: `C:\ProgramData\Novator Print Agent\`

## Linux and macOS
```
python3 novator_print_agent.py setup     # paste the Odoo URL and token
python3 novator_print_agent.py run       # or as a service: linux/novator-print-agent.service
python3 novator_print_agent.py printers  # list the printers the agent can see
```
Printing goes through CUPS. Label printers on the network can be added without a driver in the `[network_printers]` section of the configuration file: `Zebra Dock = 192.168.1.50:9100`.

## License
Licensed to buyers of Direct Print under the Odoo Proprietary License v1.0. Support: support@novator.co
