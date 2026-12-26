; The installer of the Windows version, made by build.sh with
;   makensis -DVERSION=2.6+3 -DNUMBERS=2.6.3.0 -DSTAGE=<folder> -DOUTFILE=<file>
;
; It installs for the user who runs it, without asking to be an administrator,
; into %LOCALAPPDATA%\Programs\bbcptui, like other programs that update
; themselves. Settings stay in the user's folder when it is uninstalled.

Unicode true
ManifestDPIAware true
RequestExecutionLevel user
SetCompressor /SOLID lzma

!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"

!define NAME "bbcptui"
!define UNINSTALL "Software\Microsoft\Windows\CurrentVersion\Uninstall\${NAME}"
!define TASK "bbcptui\Watcher"

Name "${NAME} ${VERSION}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\${NAME}"
InstallDirRegKey HKCU "${UNINSTALL}" "InstallLocation"
BrandingText "${NAME} ${VERSION}"

VIProductVersion "${NUMBERS}"
VIAddVersionKey "ProductName" "${NAME}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "${NAME} installer"
VIAddVersionKey "LegalCopyright" "bbcp is under the LGPL. See the licenses folder."

!define MUI_ICON "${STAGE}\bbcptui.ico"
!define MUI_UNICON "${STAGE}\bbcptui.ico"
!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\bbcp-gui.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Start ${NAME}"
; The second check box of the last page makes the desktop shortcut.
!define MUI_FINISHPAGE_SHOWREADME
!define MUI_FINISHPAGE_SHOWREADME_TEXT "Put a shortcut on the desktop"
!define MUI_FINISHPAGE_SHOWREADME_FUNCTION DesktopShortcut

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Var watcher
Var installed

; Stops the watcher, which runs from the files that are about to change, and
; waits until the window is closed. The task of the watcher stays.
!macro StopWatcher label
    InitPluginsDir
    SetOutPath "$PLUGINSDIR"
    File "stop-watcher.ps1"
    nsExec::Exec 'schtasks /End /TN "${TASK}"'
    Pop $0
    stop_${label}:
    nsExec::Exec 'powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "$PLUGINSDIR\stop-watcher.ps1" "$INSTDIR"'
    Pop $0
    ; Other results mean that it could not be found out.
    ${If} $0 == 1
        MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "${NAME} is open. Close it, then click Retry." /SD IDCANCEL IDRETRY stop_${label}
        Abort
    ${EndIf}
!macroend

Function DesktopShortcut
    CreateShortcut "$DESKTOP\${NAME}.lnk" "$INSTDIR\bbcp-gui.exe" "" "$INSTDIR\bbcptui.ico"
FunctionEnd

Section "Install"
    SetShellVarContext current
    nsExec::Exec 'schtasks /Query /TN "${TASK}"'
    Pop $watcher
    ; Earlier versions had bbcptui.exe instead of bbcp-gui.exe.
    StrCpy $installed 0
    ${If} ${FileExists} "$INSTDIR\bbcp-gui.exe"
    ${OrIf} ${FileExists} "$INSTDIR\bbcptui.exe"
        StrCpy $installed 1
    ${EndIf}
    ${If} $installed == 1
        !insertmacro StopWatcher install
        ; Files of an older version would stay importable.
        RMDir /r "$INSTDIR\app"
        RMDir /r "$INSTDIR\python"
        ; Their programs had other names.
        Delete "$INSTDIR\bbcptui.exe"
        Delete "$INSTDIR\bbcptui-watch.exe"
        Delete "$INSTDIR\bbcpcli.exe"
    ${EndIf}
    SetOutPath "$INSTDIR"
    File /r "${STAGE}\*.*"
    WriteUninstaller "$INSTDIR\uninstall.exe"

    CreateShortcut "$SMPROGRAMS\${NAME}.lnk" "$INSTDIR\bbcp-gui.exe" "" "$INSTDIR\bbcptui.ico"
    ; One that an earlier version made pointed at bbcptui.exe.
    ${If} ${FileExists} "$DESKTOP\${NAME}.lnk"
        Call DesktopShortcut
    ${EndIf}

    WriteRegStr HKCU "${UNINSTALL}" "DisplayName" "${NAME}"
    WriteRegStr HKCU "${UNINSTALL}" "DisplayVersion" "${VERSION}"
    WriteRegStr HKCU "${UNINSTALL}" "Publisher" "${NAME}"
    WriteRegStr HKCU "${UNINSTALL}" "DisplayIcon" "$INSTDIR\bbcptui.ico"
    WriteRegStr HKCU "${UNINSTALL}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${UNINSTALL}" "UninstallString" '"$INSTDIR\uninstall.exe"'
    WriteRegStr HKCU "${UNINSTALL}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
    WriteRegDWORD HKCU "${UNINSTALL}" "NoModify" 1
    WriteRegDWORD HKCU "${UNINSTALL}" "NoRepair" 1
    ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
    WriteRegDWORD HKCU "${UNINSTALL}" "EstimatedSize" $0

    ${If} $watcher == 0
        nsExec::Exec 'schtasks /Run /TN "${TASK}"'
        Pop $0
    ${EndIf}
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    !insertmacro StopWatcher uninstall
    nsExec::Exec 'schtasks /Delete /TN "${TASK}" /F'
    Pop $0
    Delete "$SMPROGRAMS\${NAME}.lnk"
    Delete "$DESKTOP\${NAME}.lnk"
    ; Only what the installer put there, in case the folder holds more.
    Delete "$INSTDIR\bbcp-gui.exe"
    Delete "$INSTDIR\bbcp-cli.exe"
    Delete "$INSTDIR\bbcp-watch.exe"
    Delete "$INSTDIR\bbcptui-ssh.exe"
    Delete "$INSTDIR\bbcptui.ico"
    Delete "$INSTDIR\README.md"
    RMDir /r "$INSTDIR\app"
    RMDir /r "$INSTDIR\python"
    RMDir /r "$INSTDIR\licenses"
    Delete "$INSTDIR\uninstall.exe"
    RMDir "$INSTDIR"
    DeleteRegKey HKCU "${UNINSTALL}"
SectionEnd
