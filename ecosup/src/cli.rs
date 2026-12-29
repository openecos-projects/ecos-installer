use clap::{Args, Parser, Subcommand, ValueEnum};
use std::path::PathBuf;

#[derive(Parser)]
#[command(version, about = "Install and run signed ECOS toolchain snapshots")]
pub struct Cli {
    #[command(flatten)]
    pub global: Global,
    #[command(subcommand)]
    pub command: Action,
}

#[derive(Args)]
pub struct Global {
    #[arg(
        long,
        global = true,
        default_value = "auto",
        value_name = "auto|cn|global|URL"
    )]
    pub mirror: String,
    #[arg(long, global = true)]
    pub offline: bool,
    #[arg(long, global = true)]
    pub json: bool,
    #[arg(long, global = true, env = "ECOS_HOME")]
    pub ecos_home: Option<PathBuf>,
    #[arg(long, global = true)]
    pub trust_root: Option<PathBuf>,
    #[arg(long,global=true,default_value="auto",value_parser=["auto","copy"])]
    pub materialize: String,
}

#[derive(Subcommand)]
pub enum Action {
    /// Verify metadata and estimate download and storage requirements
    Resolve(Target),
    /// Populate the verified archive cache
    Fetch(Target),
    /// Install, check and activate a snapshot
    Install(Target),
    #[command(subcommand)]
    Pdk(Pdk),
    List {
        #[arg(long)]
        all: bool,
    },
    /// Reclaim unreferenced managed data and stale partial downloads
    Gc {
        #[arg(long)]
        dry_run: bool,
        #[arg(long, default_value_t = 2)]
        keep_recent: usize,
    },
    Doctor {
        #[arg(long)]
        verify_integrity: bool,
        #[arg(long)]
        repair: bool,
    },
    /// Run a command in a pinned toolchain
    Exec {
        #[arg(long, conflicts_with = "snapshot")]
        profile: Option<Product>,
        #[arg(long)]
        snapshot: Option<String>,
        #[arg(long, value_name = "SHA256", conflicts_with_all = ["profile", "snapshot"])]
        binding: Option<String>,
        #[arg(last = true, required = true)]
        cmd: Vec<std::ffi::OsString>,
    },
    VerifyManifest {
        file: PathBuf,
    },
}

#[derive(ValueEnum, Clone, Copy, Debug, PartialEq)]
pub enum Product {
    Cli,
    Studio,
}
impl Product {
    pub fn name(self) -> &'static str {
        match self {
            Self::Cli => "cli",
            Self::Studio => "studio",
        }
    }
}

#[derive(Args)]
pub struct Target {
    /// Require this exact signed snapshot before planning or downloading
    #[arg(long, value_name = "SHA256")]
    pub expected_snapshot: Option<String>,
    #[arg(long,value_parser=["alpha","stable","nightly"],conflicts_with="nightly")]
    pub channel: Option<String>,
    #[arg(long)]
    pub nightly: bool,
    #[arg(long, value_name = "TAG",conflicts_with_all=["channel","version"])]
    pub nightly_tag: Option<String>,
    #[arg(long, value_name = "TAG")]
    pub version: Option<String>,
    #[arg(long, default_value = "cli")]
    pub profile: Product,
    #[arg(long,value_parser=["lite","standard","full"],conflicts_with="ecc_only")]
    pub pdk_profile: Option<String>,
    #[arg(long,conflicts_with_all=["with_toolchain","shared_pdk","managed_pdk"])]
    pub ecc_only: bool,
    #[arg(long)]
    pub with_toolchain: bool,
    /// Add ECOS Agent, ECC FE, Slang and Verilator
    #[arg(long, conflicts_with = "ecc_only")]
    pub with_agent: bool,
    /// Add CPU simulation assets and the RISC-V toolchain
    #[arg(long, conflicts_with = "ecc_only")]
    pub with_cpu_sim: bool,
    #[arg(long, value_name = "ID=PATH")]
    pub seed: Vec<String>,
    #[arg(long)]
    pub shared_pdk: Option<PathBuf>,
    /// Force installing a managed PDK instead of reusing an external PDK
    #[arg(long, conflicts_with_all = ["shared_pdk", "ecc_only"])]
    pub managed_pdk: bool,
}
impl Target {
    pub fn channel(&self) -> &'static str {
        if self.nightly || self.nightly_tag.is_some() || self.channel.as_deref() == Some("nightly")
        {
            "nightly"
        } else {
            "alpha"
        }
    }
}

#[derive(Subcommand)]
pub enum Pdk {
    Add {
        /// Only extend the profile if this binding is still active
        #[arg(long, value_name = "SHA256")]
        expected_binding: Option<String>,
        #[arg(value_parser=["lite","standard","extra","full","ccs"])]
        tier: String,
        #[arg(long,value_parser=["ss","ff","tt","hvt","lvt","svt"])]
        corner: Option<String>,
        #[arg(long, default_value = "cli")]
        profile: Product,
    },
    Status {
        #[arg(long, default_value = "cli")]
        profile: Product,
    },
    Import {
        dir: PathBuf,
        #[arg(long)]
        shared_readonly: bool,
        #[arg(long, default_value = "cli")]
        profile: Product,
    },
}
