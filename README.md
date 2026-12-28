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
zsh git curl wget eza neovim git gh python3 bat ripgrep fd fzf fastfetch
```

## Quick set up of a new linux profile:

This sets zsh as default shell, installs oh-my-zsh, clones powerlevel10k and applies my config files:

> [!WARNING]
> These are my personal dotfiles. Installation will overwrite existing configuration files and does include machine-specific Git settings.

```bash
git clone https://github.com/kimberlyeet/dotfiles.git ~/.dotfiles \
  && cd ~/.dotfiles \
  && ./install.sh
```
