using Npgsql;
using System.Collections;
using System.Data;
using System.Data.Common;

namespace TTA.DataAccess.Tests.Repository.Fakes;

/// <summary>
/// Captures the SQL text, parameters and cancellation token of every command executed through it and
/// answers each query with the next queued result set (an empty one when nothing is queued),
/// so repository calls can be asserted without a database.
/// </summary>
public sealed class RecordingDbConnection : DbConnection
{
    private readonly Queue<DataTable> _results = new();
    private ConnectionState _state = ConnectionState.Closed;

    /// <summary>Gets the commands executed through this connection.</summary>
    public List<RecordedCommand> Commands { get; } = [];

    /// <summary>Gets the transactions started on this connection.</summary>
    public List<RecordingDbTransaction> Transactions { get; } = [];

    /// <summary>
    /// Queues the result set returned by the next query that has no result yet.
    /// </summary>
    /// <param name="result">The result set.</param>
    public void EnqueueResult(DataTable result) => _results.Enqueue(result);

    /// <inheritdoc />
    [System.Diagnostics.CodeAnalysis.AllowNull]
    public override string ConnectionString { get; set; } = string.Empty;

    /// <inheritdoc />
    public override string Database => "recording";

    /// <inheritdoc />
    public override string DataSource => "recording";

    /// <inheritdoc />
    public override string ServerVersion => "0";

    /// <inheritdoc />
    public override ConnectionState State => _state;

    /// <inheritdoc />
    public override void ChangeDatabase(string databaseName) { }

    /// <inheritdoc />
    public override void Close() => _state = ConnectionState.Closed;

    /// <inheritdoc />
    public override void Open() => _state = ConnectionState.Open;

    /// <inheritdoc />
    protected override DbTransaction BeginDbTransaction(IsolationLevel isolationLevel)
    {
        var transaction = new RecordingDbTransaction(this, isolationLevel);
        Transactions.Add(transaction);

        return transaction;
    }

    /// <inheritdoc />
    protected override DbCommand CreateDbCommand() => new RecordingDbCommand(this);

    /// <summary>
    /// Represents one command executed through the <see cref="RecordingDbConnection"/>.
    /// </summary>
    /// <param name="Sql">The executed SQL text.</param>
    /// <param name="Parameters">The parameter values keyed by parameter name.</param>
    /// <param name="CancellationToken">The cancellation token the command was executed with.</param>
    public sealed record RecordedCommand(string Sql, IReadOnlyDictionary<string, object?> Parameters, CancellationToken CancellationToken);

    /// <summary>
    /// Records how a transaction started on the <see cref="RecordingDbConnection"/> was completed.
    /// </summary>
    /// <param name="connection">The owning connection.</param>
    /// <param name="isolationLevel">The requested isolation level.</param>
    public sealed class RecordingDbTransaction(DbConnection connection, IsolationLevel isolationLevel) : DbTransaction
    {
        /// <summary>Gets a value indicating whether the transaction was committed.</summary>
        public bool IsCommitted { get; private set; }

        /// <summary>Gets a value indicating whether the transaction was rolled back explicitly.</summary>
        public bool IsRolledBack { get; private set; }

        /// <inheritdoc />
        public override IsolationLevel IsolationLevel => isolationLevel;

        /// <inheritdoc />
        protected override DbConnection DbConnection => connection;

        /// <inheritdoc />
        public override void Commit() => IsCommitted = true;

        /// <inheritdoc />
        public override void Rollback() => IsRolledBack = true;
    }

    private sealed class RecordingDbCommand(RecordingDbConnection owner) : DbCommand
    {
        private readonly RecordingParameterCollection _parameters = new();

        [System.Diagnostics.CodeAnalysis.AllowNull]
        public override string CommandText { get; set; } = string.Empty;
        public override int CommandTimeout { get; set; }
        public override CommandType CommandType { get; set; } = CommandType.Text;
        public override bool DesignTimeVisible { get; set; }
        public override UpdateRowSource UpdatedRowSource { get; set; }
        protected override DbConnection? DbConnection { get; set; } = owner;
        protected override DbParameterCollection DbParameterCollection => _parameters;
        protected override DbTransaction? DbTransaction { get; set; }

        public override void Cancel() { }
        public override int ExecuteNonQuery() => throw new NotSupportedException();
        public override object? ExecuteScalar() => throw new NotSupportedException();
        public override void Prepare() { }
        protected override DbParameter CreateDbParameter() => new NpgsqlParameter();

        protected override DbDataReader ExecuteDbDataReader(CommandBehavior behavior) =>
            Record(CancellationToken.None);

        protected override Task<DbDataReader> ExecuteDbDataReaderAsync(CommandBehavior behavior, CancellationToken cancellationToken) =>
            Task.FromResult<DbDataReader>(Record(cancellationToken));

        private DataTableReader Record(CancellationToken cancellationToken)
        {
            var values = _parameters.Items.ToDictionary(p => p.ParameterName, p => p.Value is DBNull ? null : p.Value);
            owner.Commands.Add(new RecordedCommand(CommandText, values, cancellationToken));
            var result = owner._results.TryDequeue(out var queued) ? queued : new DataTable();
            return result.CreateDataReader();
        }
    }

    private sealed class RecordingParameterCollection : DbParameterCollection
    {
        public List<DbParameter> Items { get; } = [];

        public override int Count => Items.Count;
        public override object SyncRoot => ((ICollection)Items).SyncRoot;

        public override int Add(object value) { Items.Add((DbParameter)value); return Items.Count - 1; }
        public override void AddRange(Array values) { foreach (var v in values) Add(v!); }
        public override void Clear() => Items.Clear();
        public override bool Contains(object value) => Items.Contains((DbParameter)value);
        public override bool Contains(string value) => IndexOf(value) >= 0;
        public override void CopyTo(Array array, int index) => ((ICollection)Items).CopyTo(array, index);
        public override IEnumerator GetEnumerator() => Items.GetEnumerator();
        public override int IndexOf(object value) => Items.IndexOf((DbParameter)value);
        public override int IndexOf(string parameterName) => Items.FindIndex(p => p.ParameterName == parameterName);
        public override void Insert(int index, object value) => Items.Insert(index, (DbParameter)value);
        public override void Remove(object value) => Items.Remove((DbParameter)value);
        public override void RemoveAt(int index) => Items.RemoveAt(index);
        public override void RemoveAt(string parameterName) => Items.RemoveAt(IndexOf(parameterName));
        protected override DbParameter GetParameter(int index) => Items[index];
        protected override DbParameter GetParameter(string parameterName) => Items[IndexOf(parameterName)];
        protected override void SetParameter(int index, DbParameter value) => Items[index] = value;
        protected override void SetParameter(string parameterName, DbParameter value) => Items[IndexOf(parameterName)] = value;
    }
}
