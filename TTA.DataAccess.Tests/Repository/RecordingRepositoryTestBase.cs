using Moq;
using TTA.DataAccess.Repository.Base;
using TTA.DataAccess.Tests.Repository.Fakes;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Base class for repository unit tests that provides a <see cref="RecordingDbConnection"/>
/// and a connection factory returning it.
/// </summary>
public abstract class RecordingRepositoryTestBase
{
    /// <summary>Gets the connection that records every executed command.</summary>
    protected RecordingDbConnection Connection { get; } = new();

    /// <summary>Gets the connection factory that returns <see cref="Connection"/>.</summary>
    protected IDbConnectionFactory Factory { get; }

    protected RecordingRepositoryTestBase()
    {
        var factoryMock = new Mock<IDbConnectionFactory>();
        factoryMock.Setup(f => f.CreateConnection()).Returns(Connection);
        Factory = factoryMock.Object;
    }
}
