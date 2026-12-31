using System;

if (Smoke.Marker("dotnet") != "dotnet-smoke" || Smoke.Marker("other") != "other-smoke")
{
    throw new Exception("Unexpected .NET smoke marker");
}

Console.WriteLine(".NET smoke assertions passed.");
