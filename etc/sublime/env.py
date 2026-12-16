import sublime, sublime_plugin, os

__dotfiles__ = os.path.normpath(os.path.join(os.path.realpath(__file__), '..', '..', '..'))

os.environ['PATH'] = os.path.join(__dotfiles__, 'bin') + os.pathsep + os.environ['PATH']
os.environ['DOTFILES'] = __dotfiles__


