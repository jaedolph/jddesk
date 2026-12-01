# jddesk setup guide

1. Ensure bluetooth is enabled in Windows (Settings --> Bluetooth & devices)
2. Run the configuration utility "configure.bat" (follow the steps as prompted)
3. Run the "run.bat" command


## run on startup

1. Right click the "run.bat" file and select "Show more options" then click "Create shortcut"
2. Press "Windows Key + R"
3. Type "shell:startup" and press enter
4. Move the "run.bat" shortcut file to the startup folder that opens


## modify configuration

Either:

Run the "configure.bat" script again

OR

Manually edit the "jddesk.ini" file


## upgrade to the latest version

Run the "upgrade.bat" script. It downloads the latest release and replaces the program files in
this folder. Your configuration ("jddesk.ini") is kept. If jddesk is running it will be stopped,
so run "run.bat" again once the upgrade finishes.