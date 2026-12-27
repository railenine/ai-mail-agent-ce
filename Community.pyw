"""Open the local Community server manager from a graphical file manager."""
import os
import subprocess
import sys


def main():
    root = os.path.dirname(os.path.realpath(__file__))
    try:
        if sys.version_info >= (3, 11):
            command = [sys.executable, "-I", "-B", "-S", os.path.join(root, "scripts", "server_manager.py")]
            if subprocess.call(command, cwd=root, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) == 0:
                return
    except OSError:
        pass
    message = ("Не удалось открыть менеджер. Проверьте Python 3.11 или новее, браузер по умолчанию "
               "и распакованную папку Community. Инструкция в docs/server-manager.md.")
    if sys.platform == "win32":
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, "AI Mail Agent", 0x10)
    else:
        from tkinter import messagebox
        messagebox.showerror("AI Mail Agent", message)


if __name__ == "__main__":
    main()
