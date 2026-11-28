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

    private static object Internal(object instance, string name, params object[] args) =>
        instance.GetType().GetMethod(name, BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public)!
            .Invoke(instance, args)!;

    private static object Field(object instance, string name) =>
        instance.GetType().GetField(name)!.GetValue(instance)!;

    private static void Detile(string source, string destination)
    {
        var reader = Create("ForzaTechStudio.Services.SwatchbinService");
        var info = reader.GetType().GetMethod("LoadSwatchbin", new[] { typeof(string) })!
            .Invoke(reader, new object[] { source })!;
        uint width = System.Convert.ToUInt32(Property(info, "Width"));
        uint height = System.Convert.ToUInt32(Property(info, "Height"));
        uint format = System.Convert.ToUInt32(Property(info, "DxgiFormat"));
        byte mips = System.Convert.ToByte(Property(info, "MipLevels"));
        if (!(bool)Property(info, "IsDurangoFormat") || (bool)Property(info, "IsTexture3D")
            || (bool)Property(info, "IsTextureCube") || System.Convert.ToUInt32(Property(info, "Depth")) != 1)
            throw new InvalidDataException($"Expected a single-slice Durango texture: {source}");

        var converter = Create("ForzaTechStudio.Services.SwatchbinConversionService");
        var detiled = Internal(converter, "DurangoDetile", info, Property(info, "RawTextureData"))
            ?? throw new InvalidDataException($"Failed to detile Durango texture: {source}");
        var layout = detiled.GetType().GetField("Item1")!.GetValue(detiled)!;
        var data = (byte[])detiled.GetType().GetField("Item2")!.GetValue(detiled)!;
        var levels = ((IEnumerable)Field(layout, "MipLayouts")).Cast<object>().ToArray();
        uint block = (uint)Internal(converter, "GetBlockSize", format);
        using var pixels = new MemoryStream();
        for (int mip = 0; mip < mips; mip++)
        {
            uint w = Math.Max(1u, width >> mip), h = Math.Max(1u, height >> mip);
            int rows = (int)(block == 0 ? h : (h + 3) / 4);
            int rowBytes = checked((int)((uint)Internal(converter, "CalculateLinearSize", format, w, h) / rows));
            var level = levels[mip];
            int offset = System.Convert.ToInt32(Field(level, "OffsetBytes"));
            int pitch = System.Convert.ToInt32(Field(level, "PitchBytes"));
            int size = System.Convert.ToInt32(Field(level, "SizeBytes"));
            if (rowBytes == 0 || rowBytes > pitch || (rows - 1L) * pitch + rowBytes > size
                || offset < 0 || offset + (long)size > data.Length)
                throw new InvalidDataException($"Invalid Durango mip {mip}: {source}");
            for (int row = 0; row < rows; row++)
                pixels.Write(data, offset + row * pitch, rowBytes);
        }
        var dds = (byte[])Internal(converter, "CreateDdsFromLinearData", pixels.ToArray(), (int)width,
                                  (int)height, mips, format, false, false, 1u);
        File.WriteAllBytes(destination, dds);
    }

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
        if (extension == ".dds")
        {
            Detile(source, destination);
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
