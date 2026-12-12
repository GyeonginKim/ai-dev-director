on run argv
    set initialFolder to missing value
    if (count of argv) > 0 and item 1 of argv is not "" then
        try
            set initialFolder to (POSIX file (item 1 of argv)) as alias
        end try
    end if

    try
        activate
    end try
    try
        if initialFolder is missing value then
            set selectedFolder to choose folder with prompt "AI DEV DIRECTOR - 작업할 폴더 선택"
        else
            set selectedFolder to choose folder with prompt "AI DEV DIRECTOR - 작업할 폴더 선택" default location initialFolder
        end if
        return POSIX path of selectedFolder
    on error number -128
        return ""
    end try
end run
