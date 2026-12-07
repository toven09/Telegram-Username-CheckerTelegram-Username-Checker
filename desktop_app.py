"""Launch the native Python application; no Bot API token is required."""
import tkinter as tk
from tkinter import messagebox
from filelock import FileLock, Timeout

from desktop.settings import data_dir
from desktop.ui import App


def main():
    data = data_dir()
    root = tk.Tk()
    lock = FileLock(str(data / 'instance.lock'))
    try:
        lock.acquire(timeout=0)
    except Timeout:
        root.withdraw()
        messagebox.showerror('Namecheck', 'Закройте другую копию программы или старого бота.', parent=root)
        root.destroy()
        return
    try:
        App(root, data)
        root.mainloop()
    finally:
        lock.release()


if __name__ == '__main__':
    main()
