; Installs MintWeir for the current user, without administrator rights.
;
; build_installer.py runs this with the program's files and version. Everything
; except copying files is done by the bundled Python; see
; mintweir/proxy/windows_install.py. This script never reads PATH: NSIS cuts off
; texts after 1024 characters.

Unicode true
SetCompressor /SOLID lzma
SetCompressorDictSize 64
; A file that cannot be written ends the installation instead of being left out.
AllowSkipFiles off
RequestExecutionLevel user

!include LogicLib.nsh
!include MUI2.nsh
!include WinVer.nsh
!include x64.nsh

!define MARKER "mintweir-app"
!define RUN_KEY "Software\Microsoft\Windows\CurrentVersion\Run"
!define UNINSTALL_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\MintWeir"

Name "MintWeir"
OutFile "${OUTPUT}"
BrandingText "MintWeir ${VERSION}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "MintWeir"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "FileDescription" "MintWeir installer"
VIAddVersionKey "LegalCopyright" "GPL-3.0-only"

!insertmacro MUI_PAGE_LICENSE "${LICENSE}"
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_TITLE "MintWeir is installed"
!define MUI_FINISHPAGE_TEXT "Open a new terminal and run:$\r$\n$\r$\n    mintweir setup$\r$\n$\r$\nAfter an upgrade there is nothing more to do."
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Var Ran      ; exit status of "before-upgrade": 10 if the app was running
Var Output   ; what a step printed
Var Moved    ; "yes" while the previous version waits in $INSTDIR.old
Var Copying  ; "yes" while $INSTDIR is incomplete

; Run a step with the bundled Python. $0 is its exit status.
!macro Step NAME
  nsExec::ExecToStack '"$INSTDIR\python.exe" -I -m mintweir.proxy.windows_install ${NAME}'
  Pop $0
  Pop $Output
!macroend

; End the programs that run from the program directory, when its Python is too
; damaged to ask the app. Only a 64-bit PowerShell sees where 64-bit programs are,
; and this is a 32-bit one. The directory comes from the environment, because a
; user name may contain a quote.
!macro StopByForce
  nsExec::ExecToStack `"$WINDIR\sysnative\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -NonInteractive -Command "Get-Process python, pythonw, mintweir -ErrorAction SilentlyContinue | Where-Object { $$_.Path -and $$_.Path.StartsWith($$env:LOCALAPPDATA + '\Programs\MintWeir\', 'OrdinalIgnoreCase') } | Stop-Process -Force"`
  Pop $0
  Pop $Output
!macroend

; Always this directory, whatever /D= or a copied uninstaller says, because the
; whole of it is deleted.
!macro FixDirectory
  SetShellVarContext current
  StrCpy $INSTDIR "$LOCALAPPDATA\Programs\MintWeir"
!macroend

Function .onInit
  !insertmacro FixDirectory
  ${IfNot} ${RunningX64}
  ${OrIfNot} ${AtLeastWin10}
    MessageBox MB_ICONSTOP "MintWeir needs a 64-bit Windows 10 or newer." /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}
FunctionEnd

Section
  StrCpy $Ran 0
  StrCpy $Moved ""
  StrCpy $Copying ""

  ; The marker is copied last. Without it, an earlier installation was interrupted,
  ; and the version before that one, if there was one, is still complete.
  ${IfNot} ${FileExists} "$INSTDIR\${MARKER}"
  ${AndIf} ${FileExists} "$INSTDIR.old\${MARKER}"
    RMDir /r "$INSTDIR"
    Rename "$INSTDIR.old" "$INSTDIR"
  ${EndIf}
  ; What an earlier upgrade could not delete, because it still ran.
  RMDir /r "$INSTDIR.old"

  ${If} ${FileExists} "$INSTDIR\${MARKER}"
    DetailPrint "Stopping the installed version"
    !insertmacro Step "before-upgrade"
    StrCpy $Ran $0
    ${If} $Ran != 0
    ${AndIf} $Ran != 10
      ; It may be damaged, and installing again is what repairs it. Files that
      ; are really in use still prevent that below.
      DetailPrint "$Output"
      MessageBox MB_YESNO|MB_ICONEXCLAMATION "The installed version cannot be stopped; it may be damaged.$\r$\n$\r$\n$Output$\r$\n$\r$\nReplace it anyway?" /SD IDYES IDYES +2
        Abort
      !insertmacro StopByForce
      ; Starting an app that was never set up does nothing.
      StrCpy $Ran 10
    ${EndIf}
  ${EndIf}

  ${If} ${FileExists} "$INSTDIR\*.*"
    ; Moving the directory fails as a whole if a program has a file in it open, so
    ; that a failed upgrade leaves the installed version complete. A process that
    ; was just stopped can take a moment to disappear. Programs that merely run
    ; from there, such as "mintweir watch" in a terminal, do not prevent it. They
    ; keep running, but have to be started again.
    ${For} $1 1 20
      ClearErrors
      Rename "$INSTDIR" "$INSTDIR.old"
      ${IfNot} ${Errors}
        StrCpy $Moved "yes"
        ${ExitFor}
      ${EndIf}
      Sleep 500
    ${Next}
    ${If} $Moved != "yes"
      ${If} $Ran = 10
        !insertmacro Step "after-upgrade"
      ${EndIf}
      MessageBox MB_ICONSTOP "MintWeir is in use. Close every terminal that runs it, then try again. Nothing was changed." /SD IDOK
      Abort
    ${EndIf}
  ${EndIf}

  StrCpy $Copying "yes"
  ClearErrors
  SetOutPath "$INSTDIR"
  File /r /x "${MARKER}" "${PROGRAM}\*.*"
  WriteUninstaller "$INSTDIR\uninstall.exe"
  File "${PROGRAM}\${MARKER}"
  SetOutPath "$TEMP"
  ${If} ${Errors}
    MessageBox MB_ICONSTOP "The files could not be copied. Is the disk full?" /SD IDOK
    Abort
  ${EndIf}
  StrCpy $Copying ""

  !insertmacro Step "installed"
  ${If} $0 != 0
    DetailPrint "$Output"
    MessageBox MB_ICONEXCLAMATION "MintWeir is installed, but the mintweir command could not be added to PATH.$\r$\n$\r$\n$Output" /SD IDOK
  ${EndIf}

  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayName" "MintWeir"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "Publisher" "MintWeir"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "URLInfoAbout" "https://github.com/synapse-overload/mintweir"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINSTALL_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "${UNINSTALL_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "EstimatedSize" ${SIZE}
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINSTALL_KEY}" "NoRepair" 1

  StrCpy $Moved ""
  ${If} $Ran = 10
    DetailPrint "Starting the new version"
    !insertmacro Step "after-upgrade"
  ${EndIf}
  RMDir /r "$INSTDIR.old"
SectionEnd

; Also after "Cancel" while files are copied.
Function .onInstFailed
  ${If} $Copying == "yes"
    SetOutPath "$TEMP"
    RMDir /r "$INSTDIR"
  ${EndIf}
  ${If} $Moved == "yes"
    Rename "$INSTDIR.old" "$INSTDIR"
    ${If} $Ran = 10
      !insertmacro Step "after-upgrade"
    ${EndIf}
  ${EndIf}
FunctionEnd

Function un.onInit
  !insertmacro FixDirectory
FunctionEnd

Section "Uninstall"
  StrCpy $1 "keep"
  MessageBox MB_YESNO|MB_ICONQUESTION|MB_DEFBUTTON2 "Also delete your keys and settings?$\r$\n$\r$\nThis deletes the saved Azure key, the Azure sign-in and the settings of MintWeir. Choose No to keep them for a later installation." /SD IDNO IDNO +2
    StrCpy $1 "delete"

  !insertmacro Step "before-uninstall"
  ${If} $0 != 0
    DetailPrint "$Output"
    MessageBox MB_YESNO|MB_ICONEXCLAMATION "MintWeir cannot be stopped; it may be damaged.$\r$\n$\r$\n$Output$\r$\n$\r$\nRemove it anyway?" /SD IDYES IDYES +2
      Abort
    !insertmacro StopByForce
    ; Python could not do this. PATH keeps an entry that leads nowhere.
    DeleteRegValue HKCU "${RUN_KEY}" "MintWeir"
  ${EndIf}

  ${If} $1 == "delete"
    !insertmacro Step "delete-state"
    ${If} $0 != 0
      DetailPrint "$Output"
      MessageBox MB_ICONEXCLAMATION "Your keys and settings could not be deleted. They are still in $LOCALAPPDATA\mintweir; delete that directory yourself.$\r$\n$\r$\n$Output" /SD IDOK
    ${EndIf}
  ${EndIf}

  ${For} $2 1 20
    RMDir /r "$INSTDIR.old"
    RMDir /r "$INSTDIR"
    ${IfNot} ${FileExists} "$INSTDIR\*.*"
      ${ExitFor}
    ${EndIf}
    Sleep 500
  ${Next}
  DeleteRegKey HKCU "${UNINSTALL_KEY}"

  ${If} ${FileExists} "$INSTDIR\*.*"
    SetErrorLevel 1
    MessageBox MB_ICONEXCLAMATION "Some files are in use and were left in $INSTDIR." /SD IDOK
  ${EndIf}
SectionEnd
