//! Gives the programs the icon and version of bbcptui on Windows, from
//! BBCPTUI_ICON and BBCPTUI_VERSION, which packaging/windows/build.sh sets.

use std::env;
use std::path::PathBuf;
use std::process::Command;

fn main() {
    println!("cargo:rerun-if-env-changed=BBCPTUI_ICON");
    println!("cargo:rerun-if-env-changed=BBCPTUI_VERSION");
    if !env::var("TARGET").unwrap_or_default().contains("windows") {
        return;
    }
    let Ok(icon) = env::var("BBCPTUI_ICON") else { return };
    let version = env::var("BBCPTUI_VERSION").unwrap_or_else(|_| "0".into());
    // 2.6+3 is 2,6,3,0 for Windows.
    let mut numbers: Vec<u32> = version.split(['.', '+']).filter_map(|part| part.parse().ok()).collect();
    numbers.resize(4, 0);
    let numbers = numbers.iter().map(u32::to_string).collect::<Vec<_>>().join(",");
    let out = PathBuf::from(env::var("OUT_DIR").unwrap());
    let script = out.join("resources.rc");
    std::fs::write(&script, format!(r#"1 ICON "{icon}"
1 VERSIONINFO
FILEVERSION {numbers}
PRODUCTVERSION {numbers}
BEGIN
  BLOCK "StringFileInfo"
  BEGIN
    BLOCK "040904B0"
    BEGIN
      VALUE "FileDescription", "bbcptui"
      VALUE "ProductName", "bbcptui"
      VALUE "FileVersion", "{version}"
      VALUE "ProductVersion", "{version}"
    END
  END
  BLOCK "VarFileInfo"
  BEGIN
    VALUE "Translation", 0x409, 1200
  END
END
"#, icon = icon.replace('\\', "/")))
    .unwrap();
    let object = out.join("resources.o");
    let windres = env::var("WINDRES").unwrap_or_else(|_| "x86_64-w64-mingw32-windres".into());
    let status = Command::new(&windres).arg("-O").arg("coff").arg("-i").arg(&script).arg("-o").arg(&object)
        .status().unwrap_or_else(|error| panic!("cannot run {windres}: {error}"));
    assert!(status.success(), "{windres} failed");
    println!("cargo:rustc-link-arg-bins={}", object.display());
}
