// mintweir.exe: runs the bundled Python with the arguments it was given.
//
// A batch file would let cmd.exe reinterpret the arguments. The arguments are
// passed on as they were written, so nothing has to quote them again.
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;

[assembly: AssemblyTitle("MintWeir")]
[assembly: AssemblyProduct("MintWeir")]

static class Launcher
{
    static int Main()
    {
        string bin = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
        string python = Path.Combine(Path.GetDirectoryName(bin), "python.exe");

        // "-I" keeps the caller's Python settings, packages and working directory
        // out of the proxy.
        ProcessStartInfo start = new ProcessStartInfo(
            python, "-I -m mintweir.cli" + Arguments(Environment.CommandLine));
        start.UseShellExecute = false;

        // Ctrl+C reaches Python as well, which decides how to end.
        Console.CancelKeyPress += delegate(object sender, ConsoleCancelEventArgs e)
        {
            e.Cancel = true;
        };

        try
        {
            using (Process process = Process.Start(start))
            {
                process.WaitForExit();
                return process.ExitCode;
            }
        }
        catch (System.ComponentModel.Win32Exception)
        {
            Console.Error.WriteLine("Error: MintWeir is damaged; install it again.");
            return 1;
        }
    }

    // Everything after the program's own name, which may be quoted.
    static string Arguments(string line)
    {
        bool quoted = false;
        int end = 0;
        while (end < line.Length && (quoted || !char.IsWhiteSpace(line[end])))
        {
            if (line[end] == '"') quoted = !quoted;
            end++;
        }
        return line.Substring(end);
    }
}
