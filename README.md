# dotfiles

> my personal config files for windows & linux! ✨

## What am I running?

Component | Config
--- | ---
Zsh | [oh-my-zsh](.zshrc)
Prompt | [Powerlevel10k](.p10k.zsh)
PowerShell | [profile & oh my posh](Documents/PowerShell)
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

This sets zsh as default shell, installs oh-my-zsh, clones powerlevel10k and applies my configs:

> [!WARNING]
> These are my personal dotfiles. Installation will overwrite existing configuration files and does include machine-specific Git settings.

```bash
chsh -s $(which zsh) $USER \
  && curl -f https://raw.githubusercontent.com/kimberlyeet/dotfiles/refs/heads/main/.gitconfig > $HOME/.gitconfig \
  && sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended \
  && git clone --depth=1 https://github.com/romkatv/powerlevel10k.git "${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/themes/powerlevel10k" \
  && curl -f https://raw.githubusercontent.com/kimberlyeet/dotfiles/refs/heads/main/.zshrc > $HOME/.zshrc \
  && curl -f https://raw.githubusercontent.com/kimberlyeet/dotfiles/refs/heads/main/.p10k.zsh > $HOME/.p10k.zsh \
  && zsh
```
