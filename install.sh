#!/bin/bash
set -eou pipefail
trap 'echo "Error occurred at line $LINENO"' ERR

chsh -s $(which zsh) $USER
sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended --keep-zshrc
git clone --depth=1 https://github.com/romkatv/powerlevel10k.git "${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/themes/powerlevel10k"
cp -rf .p10k.zsh .zshrc .gitconfig .config .claude .codex $HOME/
zsh