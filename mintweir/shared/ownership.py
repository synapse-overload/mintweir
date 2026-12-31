"""Who owns the files that a window with administrator rights creates on Windows.

By default the group of administrators does, not the user. The private files grant
access to their owner only, and an ordinary window of the same user does not act as
an administrator. It could then not read the keys, and neither could the app after
the next sign-in.
"""

import sys

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _TOKEN_QUERY, _TOKEN_ADJUST_DEFAULT = 0x0008, 0x0080
    # TOKEN_INFORMATION_CLASS. The structures of both begin with a pointer to an
    # account's identifier, and TOKEN_OWNER has nothing else.
    _TOKEN_USER, _TOKEN_OWNER = 1, 4

    def own_new_files() -> None:
        """Make the user the owner of what this process and its children create.

        A failure changes nothing: without administrator rights the user is the
        owner anyway.
        """
        kernel, security = ctypes.WinDLL("kernel32"), ctypes.WinDLL("advapi32")
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        security.OpenProcessToken.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        security.GetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        security.SetTokenInformation.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]

        token = wintypes.HANDLE()
        access = _TOKEN_QUERY | _TOKEN_ADJUST_DEFAULT
        process = kernel.GetCurrentProcess()
        if not security.OpenProcessToken(process, access, ctypes.byref(token)):
            return
        try:
            size = wintypes.DWORD()
            user = ctypes.create_string_buffer(256)
            if security.GetTokenInformation(
                token, _TOKEN_USER, user, len(user), ctypes.byref(size)
            ):
                pointer = ctypes.sizeof(ctypes.c_void_p)
                security.SetTokenInformation(token, _TOKEN_OWNER, user, pointer)
        finally:
            kernel.CloseHandle(token)

else:

    def own_new_files() -> None:
        """Do nothing: sudo makes root the owner, as a system-wide proxy needs."""
