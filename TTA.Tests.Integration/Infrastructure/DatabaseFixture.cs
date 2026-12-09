using Dapper;
using Npgsql;
using Respawn;
using Testcontainers.PostgreSql;
using TTA.DataAccess.Infrastructure;
using TTA.DataAccess.Repository.Base;

namespace TTA.Tests.Integration.Infrastructure;

/// <summary>
/// Shared xUnit fixture that manages the lifecycle of a containerized PostgreSQL instance
/// for integration tests, applying SQL schema/seed scripts and resetting data between tests.
/// </summary>
public class DatabaseFixture : IAsyncLifetime
{
    static DatabaseFixture()
    {
        // This ensures that Dapper understands DateOnly in all tests
        SqlMapper.AddTypeHandler(new DateOnlyTypeHandler());
    }

    // Pass the image name directly into the constructor
    private readonly PostgreSqlContainer _dbContainer = new PostgreSqlBuilder("postgres:16-alpine")
        .WithDatabase("tta_test_db")
        .WithUsername("test_user")
        .WithPassword("test_password")
        .Build();

    /// <summary>
    /// Gets the connection factory targeting the running PostgreSQL test container.
    /// </summary>
    public IDbConnectionFactory ConnectionFactory { get; private set; } = null!;

    internal PostgreSqlContainer Container => _dbContainer;

    private Respawner _respawner = null!;

    /// <summary>
    /// Starts the PostgreSQL container, applies all SQL scripts, and initializes Respawn.
    /// Disposes the container if initialization fails so no orphaned container is left behind.
    /// </summary>
    /// <returns>A task representing the asynchronous initialization operation.</returns>
    public async Task InitializeAsync()
    {
        try
        {
            await _dbContainer.StartAsync();
            var connString = _dbContainer.GetConnectionString();

            ConnectionFactory = new TestConnectionFactory(connString);

            await ApplyMigrationsAsync(connString);

            // Prepare Respawner
            using var conn = new NpgsqlConnection(connString);
            await conn.OpenAsync();

            _respawner = await Respawner.CreateAsync(conn, new RespawnerOptions
            {
                DbAdapter = DbAdapter.Postgres,
                SchemasToInclude = ["public", "auth"]
            });
        }
        catch
        {
            await _dbContainer.DisposeAsync();
            throw;
        }
    }

    private static async Task ApplyMigrationsAsync(string connectionString)
    {
        // Finding scripts path by walking up from the executable directory
        var scriptsPath = FindSqlScriptsPath();

        if (!Directory.Exists(scriptsPath))
            throw new DirectoryNotFoundException($"SQL scripts folder not found at: {Path.GetFullPath(scriptsPath)}");

        var sqlFiles = Directory.GetFiles(scriptsPath, "*.sql").OrderBy(f => f);

        using var conn = new NpgsqlConnection(connectionString);
        await conn.OpenAsync();

        foreach (var file in sqlFiles)
        {
            var sql = await File.ReadAllTextAsync(file);
            using var cmd = new NpgsqlCommand(sql, conn);
            await cmd.ExecuteNonQueryAsync();
        }
    }

    private static string FindSqlScriptsPath()
    {
        var startDirectory = AppContext.BaseDirectory;
        var current = new DirectoryInfo(startDirectory);

        while (current != null)
        {
            // Look for the project structure relative to solution root
            var candidate = Path.Combine(current.FullName, "TTA.DataAccess", "SQLScripts");

            if (Directory.Exists(candidate))
            {
                return candidate;
            }

            current = current.Parent;
        }

        throw new DirectoryNotFoundException(
            $"Could not find SQLScripts folder walking up from {startDirectory}. " +
            "Ensure TTA.DataAccess/SQLScripts exists in the solution.");
    }

    /// <summary>
    /// Resets the test database tables to a clean state using Respawn.
    /// </summary>
    /// <returns>A task representing the asynchronous reset operation.</returns>
    public async Task ResetDatabaseAsync()
    {
        using var conn = new NpgsqlConnection(_dbContainer.GetConnectionString());
        await conn.OpenAsync();
        await _respawner.ResetAsync(conn);
    }

    /// <summary>
    /// Stops and removes the PostgreSQL test container and releases its resources.
    /// </summary>
    /// <returns>A task representing the asynchronous disposal operation.</returns>
    public async Task DisposeAsync() => await _dbContainer.DisposeAsync();
}