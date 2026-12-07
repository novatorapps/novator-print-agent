; Novator Print Agent - Windows installer (Inno Setup 6)
; Silent install: NovatorPrintAgentSetup.exe /VERYSILENT /URL=https://erp.example.com [/TOKEN=nvp_...] [/RELAYTOKEN=nvr_...] [/DB=name]
; TOKEN: Direct Print. RELAYTOKEN: secure backup of the Pakistan Tax apps. At least one of them.

#ifndef AppVersion
  #define AppVersion "1.1.0"
#endif

[Setup]
AppId={{7C4E2A51-3B8D-4F2E-9A61-5A0E7D1C2B90}
AppName=Novator Print Agent
AppVersion={#AppVersion}
AppPublisher=Novator Technologies
AppPublisherURL=https://www.novator.co
AppSupportURL=mailto:support@novator.co
DefaultDirName={autopf}\Novator Print Agent
DisableProgramGroupPage=yes
DisableDirPage=yes
OutputDir=..\dist
OutputBaseFilename=NovatorPrintAgentSetup
PrivilegesRequired=admin
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
UninstallDisplayName=Novator Print Agent
UninstallDisplayIcon={app}\NovatorPrintAgent.exe

[Dirs]
Name: "{commonappdata}\Novator Print Agent"; Permissions: users-modify

[Files]
Source: "..\dist\NovatorPrintAgent.exe"; DestDir: "{app}"; Flags: ignoreversion

[INI]
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "odoo"; Key: "url"; String: "{code:GetUrl}"; Check: HasPrintToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "odoo"; Key: "token"; String: "{code:GetToken}"; Check: HasPrintToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "odoo"; Key: "database"; String: "{code:GetDb}"; Check: HasPrintToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "odoo"; Key: "poll_seconds"; String: "3"; Check: HasPrintToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "relay"; Key: "url"; String: "{code:GetUrl}"; Check: HasRelayToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "relay"; Key: "token"; String: "{code:GetRelayToken}"; Check: HasRelayToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "relay"; Key: "database"; String: "{code:GetDb}"; Check: HasRelayToken
Filename: "{commonappdata}\Novator Print Agent\novator_print_agent.ini"; Section: "relay"; Key: "port"; String: "8737"; Check: HasRelayToken

[Run]
; start with every user session (printers are per user on Windows), and right now
Filename: "{sys}\schtasks.exe"; Parameters: "/Create /F /TN ""Novator Print Agent"" /SC ONLOGON /RU ""BUILTIN\Users"" /TR ""\""{app}\NovatorPrintAgent.exe\"" run"""; Flags: runhidden waituntilterminated
Filename: "{app}\NovatorPrintAgent.exe"; Parameters: "run"; Flags: nowait runasoriginaluser; Check: not WizardSilent

[UninstallRun]
Filename: "{sys}\taskkill.exe"; Parameters: "/F /IM NovatorPrintAgent.exe"; Flags: runhidden; RunOnceId: "KillAgent"
Filename: "{sys}\schtasks.exe"; Parameters: "/Delete /F /TN ""Novator Print Agent"""; Flags: runhidden; RunOnceId: "DeleteTask"

[Code]
var
  OdooPage: TInputQueryWizardPage;

procedure InitializeWizard;
begin
  OdooPage := CreateInputQueryPage(wpWelcome,
    'Connect to Odoo',
    'Direct Print: Direct Print > Configuration > Print Agents > Connect Agent. Secure backup (Pakistan Tax): Accounting > Pakistan Tax > Novator Agents > Connect Agent.',
    'Paste the Odoo URL and the token(s) shown there: fill in one token or both. Leave Database empty if your Odoo has one database.');
  OdooPage.Add('Odoo URL (for example https://erp.example.com):', False);
  OdooPage.Add('Direct Print token (nvp_..., optional):', False);
  OdooPage.Add('Database (optional):', False);
  OdooPage.Add('Secure backup token (nvr_..., optional):', False);
  OdooPage.Values[0] := ExpandConstant('{param:URL|}');
  OdooPage.Values[1] := ExpandConstant('{param:TOKEN|}');
  OdooPage.Values[2] := ExpandConstant('{param:DB|}');
  OdooPage.Values[3] := ExpandConstant('{param:RELAYTOKEN|}');
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if (CurPageID = OdooPage.ID) then
  begin
    if (Trim(OdooPage.Values[0]) = '') or ((Trim(OdooPage.Values[1]) = '') and (Trim(OdooPage.Values[3]) = '')) then
    begin
      MsgBox('Please enter the Odoo URL and at least one token.', mbError, MB_OK);
      Result := False;
    end
    else if (Trim(OdooPage.Values[1]) <> '') and (Pos('nvp_', Trim(OdooPage.Values[1])) <> 1) then
    begin
      MsgBox('The Direct Print token starts with nvp_. Copy it again from Odoo.', mbError, MB_OK);
      Result := False;
    end
    else if (Trim(OdooPage.Values[3]) <> '') and (Pos('nvr_', Trim(OdooPage.Values[3])) <> 1) then
    begin
      MsgBox('The secure backup token starts with nvr_. Copy it again from Odoo.', mbError, MB_OK);
      Result := False;
    end;
  end;
end;

function GetUrl(Param: String): String;
begin
  Result := Trim(OdooPage.Values[0]);
end;

function GetToken(Param: String): String;
begin
  Result := Trim(OdooPage.Values[1]);
end;

function GetDb(Param: String): String;
begin
  Result := Trim(OdooPage.Values[2]);
end;

function GetRelayToken(Param: String): String;
begin
  Result := Trim(OdooPage.Values[3]);
end;

function HasPrintToken: Boolean;
begin
  Result := Trim(OdooPage.Values[1]) <> '';
end;

function HasRelayToken: Boolean;
begin
  Result := Trim(OdooPage.Values[3]) <> '';
end;
