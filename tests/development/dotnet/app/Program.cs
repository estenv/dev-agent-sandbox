using System;

Console.WriteLine(Smoke.Marker("dotnet"));

public static class Smoke
{
    public static string Marker(string toolchain) => $"{toolchain}-smoke";
}
