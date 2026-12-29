#!/bin/bash
set -euo pipefail
trap 'echo "Error occurred at line $LINENO"' ERR
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

missing=()

for cmd in zsh git curl chsh; do
    command -v "$cmd" >/dev/null || missing+=("$cmd")
done

if (( ${#missing[@]} )); then
    printf 'Missing commands: %s\n' "${missing[*]}" >&2
    exit 1
fi

for cmd in eza vim python3 ssh-keygen; do
    if ! command -v "$cmd" >/dev/null; then
        printf 'Warning: %s is not installed\n' "$cmd" >&2
    fi
done

if [[ ! -f "$HOME/.oh-my-zsh/oh-my-zsh.sh" ]]; then
    sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended --keep-zshrc
fi

theme="${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/themes/powerlevel10k"
if [[ ! -f "$theme/powerlevel10k.zsh-theme" ]]; then
    git clone --depth=1 https://github.com/romkatv/powerlevel10k.git "${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/themes/powerlevel10k"
fi

cp -rf .p10k.zsh .zshrc .gitconfig .config .claude .codex "$HOME/"
chsh -s $(command -v zsh) $USER
exec zsh