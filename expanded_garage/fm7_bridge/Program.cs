#nullable enable
using System;
using System.Collections;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Runtime.Loader;

internal static class Program
{
    private static Assembly studio = null!;
    private static Assembly bundles = null!;
    private static object target = null!;
    private static object modelConverter = null!;
    private static object sceneConverter = null!;

    private static object Create(string name) =>
        Activator.CreateInstance(studio.GetType(name) ?? bundles.GetType(name, true)!)!;

    private static object? Invoke(object instance, string method, params object?[] args) =>
        instance.GetType().GetMethod(method)!.Invoke(instance, args);

    private static object Property(object instance, string name) =>
        instance.GetType().GetProperty(name)!.GetValue(instance)!;

    private static void Check(object result, bool checkSuccess)
    {
        foreach (var key in new[] { "Warnings", "Errors" })
            foreach (var item in (IEnumerable)Property(result, key))
                Console.WriteLine($"{key}: {item}");
        if (((IList)Property(result, "Errors")).Count != 0 || (checkSuccess && !(bool)Property(result, "Success")))
            throw new InvalidDataException("ForzaTech Studio conversion failed");
    }

    private static void Convert(string source, string destination)
    {
        var options = Create("ForzaTechStudio.Services.ConversionOptions");
        Directory.CreateDirectory(Path.GetDirectoryName(destination)!);
        var extension = Path.GetExtension(source).ToLowerInvariant();
        if (extension == ".swatchbin")
        {
            var converter = Create("ForzaTechStudio.Services.SwatchbinConversionService");
            converter.GetType().GetMethod("ConvertDurangoToPc", new[] {typeof(string), typeof(string)})!
                .Invoke(converter, new object[] {source, destination});
            return;
        }
        if (extension == ".carbin")
        {
            Check(Invoke(sceneConverter, "ConvertCarbin", source, destination, target, options)!, true);
            return;
        }
        if (extension != ".modelbin")
            throw new InvalidDataException($"Unsupported bridge input {source}");
        using var input = File.OpenRead(source);
        using var output = File.Create(destination);
        var bundle = Create("ForzaTools.Bundles.Bundle");
        Invoke(bundle, "Load", input);
        foreach (var blob in (IEnumerable)Property(bundle, "Blobs"))
            if (System.Convert.ToUInt32(Property(blob!, "Tag")) == 0xBAD00000)
                throw new InvalidDataException($"Unreadable model bundle: {source}");
        var result = Create("ForzaTechStudio.Services.ConversionResult");
        Invoke(modelConverter, "ConvertModelbinBundle", bundle, target, result, options);
        Check(result, false);
        Invoke(bundle, "SerializeConverted", output);
    }

    private static int Main(string[] args)
    {
        if (args.Length != 3)
        {
            Console.Error.WriteLine("Usage: FM7Bridge <ForzaTech Studio folder> <input folder> <output folder>");
            return 2;
        }
        try
        {
            var directory = Path.GetFullPath(args[0]);
            Environment.SetEnvironmentVariable("PATH", directory + Path.PathSeparator + Environment.GetEnvironmentVariable("PATH"));
            AssemblyLoadContext.Default.Resolving += (context, name) =>
            {
                foreach (var folder in new[] { directory, Path.Combine(directory, "libs") })
                {
                    var path = Path.Combine(folder, $"{name.Name}.dll");
                    if (File.Exists(path))
                        return context.LoadFromAssemblyPath(path);
                }
                return null;
            };
            studio = AssemblyLoadContext.Default.LoadFromAssemblyPath(Path.Combine(directory, "ForzaTech Studio.dll"));
            bundles = Assembly.Load("ForzaTools.Bundles");
            target = Enum.Parse(studio.GetType("ForzaTechStudio.Services.ForzaGameTarget", true)!, "FH4");
            modelConverter = Create("ForzaTechStudio.Services.ModelbinConversionService");
            sceneConverter = Create("ForzaTechStudio.Services.CarbinConversionService");

            var root = Path.GetFullPath(args[1]);
            var output = Path.GetFullPath(args[2]);
            foreach (var source in Directory.EnumerateFiles(root, "*", SearchOption.AllDirectories).Order())
            {
                var member = Path.GetRelativePath(root, source);
                Console.WriteLine($"Converting {member}");
                Convert(source, Path.Combine(output, member));
            }
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error);
            return 1;
        }
    }
}
