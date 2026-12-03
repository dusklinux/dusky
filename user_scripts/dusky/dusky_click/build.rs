use std::path::PathBuf;
use std::process::Command;

fn pkg_config_args(flag: &str, library: &str) -> Vec<String> {
    let output = match Command::new("pkg-config").args([flag, library]).output() {
        Ok(out) if out.status.success() => out,
        _ => return Vec::new(),
    };

    String::from_utf8_lossy(&output.stdout)
        .split_whitespace()
        .map(ToOwned::to_owned)
        .collect()
}

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-changed=src/pw_shim.c");

    let mut build = cc::Build::new();
    build
        .file("src/pw_shim.c")
        .warnings(true)
        .flag_if_supported("-std=gnu11")
        .flag_if_supported("-O3")
        .define("_REENTRANT", None);

    let cflags = pkg_config_args("--cflags", "libpipewire-0.3");
    let mut has_include = false;

    for token in &cflags {
        if let Some(dir) = token.strip_prefix("-I") {
            if !dir.is_empty() {
                build.include(dir);
                has_include = true;
            }
        } else if let Some(def) = token.strip_prefix("-D") {
            if let Some((key, val)) = def.split_once('=') {
                build.define(key, Some(val));
            } else if !def.is_empty() {
                build.define(def, None);
            }
        }
    }

    if !has_include {
        for fallback in ["/usr/include/pipewire-0.3", "/usr/include/spa-0.2"] {
            let path = PathBuf::from(fallback);
            if path.is_dir() {
                build.include(path);
            }
        }
    }

    build.compile("pw_shim");

    for lib in ["libpipewire-0.3", "libudev"] {
        for token in pkg_config_args("--libs-only-L", lib) {
            if let Some(dir) = token.strip_prefix("-L")
                && !dir.is_empty()
            {
                println!("cargo:rustc-link-search=native={dir}");
            }
        }
    }

    println!("cargo:rustc-link-lib=pipewire-0.3");
    println!("cargo:rustc-link-lib=udev");
}
