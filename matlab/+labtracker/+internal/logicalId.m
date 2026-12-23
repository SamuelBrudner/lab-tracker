function value = logicalId(path)
%LOGICALID Use a relative path in the working folder and a full URI outside it.
file = javaObject('java.io.File', labtracker.internal.textOf(path)).getCanonicalFile();
cwd = javaObject('java.io.File', pwd).getCanonicalFile();
fullPath = char(file.getPath());
cwdPath = char(cwd.getPath());
prefix = [cwdPath, filesep];
if strncmp(fullPath, prefix, numel(prefix))
    value = fullPath(numel(prefix) + 1:end);
else
    value = labtracker.internal.fileUri(fullPath);
end
value = strrep(value, filesep, '/');
end
