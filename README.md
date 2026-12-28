## Setup new Linux Profile

This sets zsh as default shell, installs oh-my-zsh, clones powerlevel10k and installs my configs:

```bash
chsh -s $(which zsh) $USER \
  && curl https://raw.githubusercontent.com/kimberlyeet/dotfiles/refs/heads/main/.gitconfig > $HOME/.gitconfig \
  && sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended \
  && git clone --depth=1 https://github.com/romkatv/powerlevel10k.git "${ZSH_CUSTOM:-$HOME/.oh-my-zsh/custom}/themes/powerlevel10k" \
  && curl https://raw.githubusercontent.com/kimberlyeet/dotfiles/refs/heads/main/.zshrc > $HOME/.zshrc \
  && curl https://raw.githubusercontent.com/kimberlyeet/dotfiles/refs/heads/main/.p10k.zsh > $HOME/.p10k.zsh \
  && zsh
```
