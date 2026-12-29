# dotfiles

> my personal config files for windows & linux! ✨

## What am I running?

Component | Config
--- | ---
Zsh | [oh-my-zsh](.zshrc)
Prompt | [Powerlevel10k](.p10k.zsh)
PowerShell 7 | [profile & oh my posh](Documents/PowerShell)
Git | [.gitconfig](.gitconfig)
Windows Terminal | [settings.json](AppData/Local/Packages/Microsoft.WindowsTerminal_8wekyb3d8bbwe/LocalState/settings.json)
VSCode | [settings.json](AppData/Roaming/Code/User/settings.json)
Claude Code | [settings & hooks](.claude)
Codex | [settings & hooks](.codex)

## My default packages?

```bash
zsh curl wget eza neovim git python3 bat ripgrep fd fzf fastfetch
```

## Quick setup of a new Linux profile:

This sets zsh as default shell, installs oh-my-zsh, clones powerlevel10k and applies my config files:

> [!WARNING]
> These are my personal dotfiles. Installation will overwrite existing configuration files and does include machine-specific Git settings.

### Fresh install:

```bash
git clone https://github.com/kimberlyeet/dotfiles.git ~/.dotfiles \
  && ~/.dotfiles/install.sh
```

### Update and reapply:

```bash
git -C ~/.dotfiles pull --ff-only \
  && ~/.dotfiles/install.sh
```

### Reapply existing configuration:

```bash
~/.dotfiles/install.sh
```