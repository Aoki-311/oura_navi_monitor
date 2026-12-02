from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MeasurementState = Literal["measured", "partial", "not_measured", "no_usage"]
MeasurementReason = Literal[
    "complete",
    "no_usage",
    "population_without_usage",
    "historical_unavailable",
    "current_data_gap",
    "mixed_history_and_current_gap",
    "mixed_no_usage_and_data_gap",
]


class AnalyticsModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class DataFreshness(AnalyticsModel):
    state: Literal["fresh", "stale", "unknown"]
    dataThrough: str
    publishedAt: str = ""
    freshUntil: str = ""


class RateMeasurement(AnalyticsModel):
    value: float | None
    measuredCount: int
    totalCount: int
    measurementState: MeasurementState
    measurementReason: MeasurementReason


class LatencyMeasurement(AnalyticsModel):
    valueMs: int | None
    measuredCount: int
    totalCount: int
    measurementState: MeasurementState
    measurementReason: MeasurementReason


class MeasurementCoverage(AnalyticsModel):
    measuredCount: int
    totalCount: int
    measurementState: MeasurementState
    measurementReason: MeasurementReason


class AnalyticsAxisQuality(MeasurementCoverage):
    isolatedCount: int


class SourcePipelineQuality(AnalyticsModel):
    publishedRunId: str
    latestRunId: str
    latestRunStatus: str
    latestRunErrorCode: str
    latestRunFinishedAt: str
    diagnosticsStatus: Literal["available", "unavailable"] = "available"
    diagnosticsErrorCode: str = ""
    state: Literal["clean", "degraded", "blocked", "unknown", "unavailable"]
    quarantinedEventCount: int
    deduplicatedDeliveryCount: int
    repairedDuplicateFactCount: int
    axisUnmeasuredFindingCount: int
    unattributedQuestionCount: int | None = None
    batchBlockingFailureCount: int


class AnalyticsQuality(AnalyticsModel):
    contractVersion: Literal["dashboard_events_v2"]
    isolatedEventCount: int
    totalEventCount: int
    classification: AnalyticsAxisQuality
    task: AnalyticsAxisQuality
    product: AnalyticsAxisQuality
    sourcePipeline: SourcePipelineQuality


class ContentDiagnostics(AnalyticsModel):
    state: Literal["complete", "degraded"]
    labelCatalogStatus: Literal[
        "available", "partial", "unavailable", "not_applicable"
    ]
    rosterStatus: Literal["available", "partial"]
    rosterIsolatedCount: int = Field(ge=0)
    labelIssues: list[str] = Field(default_factory=list)
    exportScopeConfirmed: bool = False
    rosterIssueCounts: dict[str, int]
    issues: list[str]


class AttemptCounts(AnalyticsModel):
    answerAttempts: int | None = Field(default=None, ge=0)
    unlinkedAttempts: int | None = Field(default=None, ge=0)


class Kpis(AttemptCounts):
    questions: int | None = Field(default=None, ge=0)
    activeUsers: int
    adoptionRate: float | None
    returnRate: float | None
    questionsPerActiveUser: float | None
    completeDelivery: RateMeasurement
    p95Latency: LatencyMeasurement


class HourlyQuestion(AnalyticsModel):
    hour: str
    count: int


class DistributionRow(AnalyticsModel):
    key: str
    count: int
    rate: float | None
    label: str | None = None


class UsageTrendRow(AnalyticsModel):
    date: str
    activeUsers: int | None = None
    questions: int | None = None
    isPartial: bool


class ActivitySegment(AnalyticsModel):
    key: Literal["high", "middle", "low", "dormant", "unused", "pending"]
    label: str
    count: int
    rate: float | None


class ActivityStack(AnalyticsModel):
    label: str
    total: int
    segments: list[ActivitySegment]


class CountRow(AnalyticsModel):
    label: str
    count: int


class ProductTaskCell(AnalyticsModel):
    product: str
    task: str
    taskLabel: str
    count: int


class MissingProductReasons(AnalyticsModel):
    unmeasured: int
    noCandidate: int
    unresolved: int
    noPrimary: int


class MissingTaskReasons(AnalyticsModel):
    unmeasured: int
    empty: int
    unclassified: int


class ProductBreakdown(AnalyticsModel):
    answerAttempts: int
    firstQuestions: int
    linkedExtraAttempts: int
    unlinkedAttempts: int
    primaryProductQuestions: int
    topTenQuestions: int
    typedProductQuestions: int
    untypedProductQuestions: int
    taskAssignments: int
    missingProductReasons: MissingProductReasons
    missingTypeReasons: MissingTaskReasons


class ProductResolution(AnalyticsModel):
    candidateCount: int
    resolvedCount: int
    unresolvedQuestions: int
    resolutionRate: float | None
    measuredCount: int
    totalCount: int
    measurementState: MeasurementState
    measurementReason: MeasurementReason


class RegionRow(AnalyticsModel):
    areaKey: str
    area: str
    rosterUsers: int
    activeUsers: int
    questions: int
    adoptionRate: float | None
    returnRate: float | None


USER_SORT_PATTERN = r"^(name_asc|(id|role|area|employment|year|last|days|messages|success|activity)_(asc|desc))$"
FacetValue = Annotated[str, Field(min_length=1, max_length=120)]


class UserFilterOptions(AnalyticsModel):
    area: list[FacetValue] = Field(default_factory=list)
    role: list[FacetValue] = Field(default_factory=list)
    employmentType: list[FacetValue] = Field(default_factory=list)
    hireYear: list[FacetValue] = Field(default_factory=list)
    lastDate: list[FacetValue] = Field(default_factory=list)
    activeDays: list[FacetValue] = Field(default_factory=list)
    questions: list[FacetValue] = Field(default_factory=list)
    successRate: list[FacetValue] = Field(default_factory=list)
    activityLevel: list[FacetValue] = Field(default_factory=list)


class UserFilters(UserFilterOptions):
    @field_validator("*")
    @classmethod
    def limit_selections(cls, values: list[str]) -> list[str]:
        if len(values) > 100:
            raise ValueError("各列で選択できる条件は100件までです。")
        return values


class UserRow(AttemptCounts):
    modes: list[DistributionRow] = Field(default_factory=list)
    attemptModes: list[DistributionRow] = Field(default_factory=list)
    p95Latency: LatencyMeasurement | None = None
    rosterId: str
    area: str
    areaKey: str
    workplace: str
    role: str
    department: str
    employmentType: str = "-"
    hireYear: int | None = None
    lastActiveAt: str
    activeDays7: int
    userMessageCount7: int
    activeDaysInPeriod: int | None = Field(ge=0)
    userMessageCountInPeriod: int = Field(ge=0)
    completeDelivery: RateMeasurement
    activity: Literal["high", "middle", "low", "dormant", "unused"] | None
    businessQuestionDays: int | None = None
    businessQuestionCount: int | None = None
    businessUsageDays: int | None = None
    weekendQuestionCount: int | None = None
    activityLastUsedAt: str | None = None
    activityLabel: str


class UserProfile(AnalyticsModel):
    rosterId: str
    area: str
    workplace: str
    role: str
    department: str
    employmentType: str = "-"
    hireYear: int | None = None
    mrExperience: str


class UserSummary(AttemptCounts):
    lastActiveAt: str
    activeDays: int | None
    questions: int
    questionsPerActiveDay: float | None
    completeDelivery: RateMeasurement
    p95Latency: LatencyMeasurement


MINIMUM_COMPARISON_PEERS = 2


class PeerComparison(AnalyticsModel):
    label: str
    peerCount: int
    activeDaysPeerCount: int = Field(ge=0)
    minimumPeerCount: Literal[2] = MINIMUM_COMPARISON_PEERS
    averageQuestions: float | None
    averageActiveDays: float | None
    averageCompleteDelivery: RateMeasurement


class UserComparisons(AnalyticsModel):
    area: PeerComparison
    role: PeerComparison


class UserTrendRow(AttemptCounts):
    date: str
    questions: int
    completeDelivery: RateMeasurement
    isPartial: bool


class ConversationSourceWarning(AnalyticsModel):
    code: Literal["space_mismatch", "invalid_message_count"]
    count: int


class ConversationRow(AnalyticsModel):
    modes: list[Literal["internal", "websearch"]] = Field(default_factory=list)
    spaceId: Literal["lcs", "misw", "unattributed"] = "unattributed"
    conversationId: str
    title: str
    messageCount: int | None
    updatedAt: str
    updatedAtJst: str


class UsagePanelResponse(AnalyticsModel):
    cohort: Literal["all", "dm", "hcs", "block"] = "all"
    scope: Literal["global"]
    scopePolicyVersion: str
    rosterFingerprint: str
    contentFingerprint: str
    publishedRunId: str
    newsPublishedRunId: str = ""
    windowStart: str
    windowEnd: str
    windowTimezone: str
    scopeUserCount: int
    freshness: DataFreshness


class EnvironmentResponse(UsagePanelResponse):
    hourlyQuestions: list[HourlyQuestion]
    deviceDistribution: list[DistributionRow]
    deviceMeasurement: MeasurementCoverage
    modeDistribution: list[DistributionRow]
    attemptModes: list[DistributionRow] = Field(default_factory=list)
    attemptModeMeasurement: MeasurementCoverage | None = None
    modeMeasurement: MeasurementCoverage


class TrendResponse(UsagePanelResponse):
    usageTrend: list[UsageTrendRow]
    requestTasks: list[DistributionRow]
    taskMeasurement: MeasurementCoverage


class ActivityResponse(UsagePanelResponse):
    activityBusinessDays: int
    activityHeavyMinDays: int
    activityCoreMinDays: int
    activityUnclassified: int = 0
    activityPendingReasons: dict[Literal["unbound", "question_coverage", "history_coverage"], int] = Field(default_factory=dict)
    activityDistribution: list[ActivitySegment]
    activityByArea: list[ActivityStack]
    activityByRole: list[ActivityStack]


class ProductsResponse(UsagePanelResponse):
    topProducts: list[CountRow]
    productRanking: list[CountRow]
    productBreakdown: ProductBreakdown
    productTaskMatrix: list[ProductTaskCell]
    productResolution: ProductResolution


class OverviewResponse(ActivityResponse, ProductsResponse):
    contentDiagnostics: ContentDiagnostics
    analyticsQuality: AnalyticsQuality
    kpis: Kpis
    hourlyQuestions: list[HourlyQuestion]
    deviceDistribution: list[DistributionRow]
    deviceMeasurement: MeasurementCoverage
    modeDistribution: list[DistributionRow]
    attemptModes: list[DistributionRow] = Field(default_factory=list)
    attemptModeMeasurement: MeasurementCoverage | None = None
    modeMeasurement: MeasurementCoverage
    usageTrend: list[UsageTrendRow]
    requestTasks: list[DistributionRow]
    taskMeasurement: MeasurementCoverage


class RegionsResponse(AnalyticsModel):
    cohort: Literal["all", "dm", "hcs", "block"] = "all"
    scope: Literal["global"]
    scopePolicyVersion: str
    rosterFingerprint: str
    contentFingerprint: str
    publishedRunId: str
    newsPublishedRunId: str = ""
    windowStart: str
    windowEnd: str
    windowTimezone: str
    contentDiagnostics: ContentDiagnostics
    scopeUserCount: int
    freshness: DataFreshness
    regions: list[RegionRow]


class UsersResponse(AnalyticsModel):
    usageFingerprint: str = ""
    cohort: Literal["all", "dm", "hcs", "block"] = "all"
    scope: Literal["global", "user_map"]
    scopePolicyVersion: str
    rosterFingerprint: str
    contentFingerprint: str
    publishedRunId: str
    newsPublishedRunId: str = ""
    windowStart: str
    windowEnd: str
    windowTimezone: str
    contentDiagnostics: ContentDiagnostics
    scopeUserCount: int
    freshness: DataFreshness
    filterOptions: UserFilterOptions = Field(default_factory=UserFilterOptions)
    users: list[UserRow]


class PersonalProductResolution(ProductResolution):
    primaryProductQuestionCount: int | None = Field(default=None, ge=0)


class UserDetailBase(AnalyticsModel):
    usageFingerprint: str = ""
    scope: Literal["user_map"]
    scopePolicyVersion: str
    rosterFingerprint: str
    contentFingerprint: str
    publishedRunId: str
    newsPublishedRunId: str = ""
    windowStart: str
    windowEnd: str
    windowTimezone: str
    contentDiagnostics: ContentDiagnostics
    freshness: DataFreshness
    analyticsQuality: AnalyticsQuality
    profile: UserProfile
    summary: UserSummary
    trend: list[UserTrendRow]
    products: list[CountRow]
    productResolution: PersonalProductResolution
    tasks: list[DistributionRow]
    taskMeasurement: MeasurementCoverage
    questionCategories: list[DistributionRow]
    questionCategoryMeasurement: MeasurementCoverage
    modes: list[DistributionRow]
    attemptModes: list[DistributionRow] = Field(default_factory=list)
    attemptModeMeasurement: MeasurementCoverage | None = None
    modeMeasurement: MeasurementCoverage
    devices: list[DistributionRow]
    deviceMeasurement: MeasurementCoverage


class UserDetailResponse(UserDetailBase):
    comparisons: UserComparisons


class UserCoreResponse(UserDetailBase):
    comparisonsDeferred: Literal[True]


class UserComparisonResponse(AnalyticsModel):
    scope: Literal["user_map"]
    scopePolicyVersion: str
    rosterFingerprint: str
    contentFingerprint: str
    publishedRunId: str
    newsPublishedRunId: str
    windowStart: str
    windowEnd: str
    windowTimezone: str
    rosterId: str
    personalUsageFingerprint: str
    usageFingerprint: str
    comparisons: UserComparisons


class ConversationPage(AnalyticsModel):
    nextCursor: str


class ConversationsResponse(AnalyticsModel):
    sourceWarnings: list[ConversationSourceWarning] = []
    page: ConversationPage
    status: Literal["ready", "identity_unmatched", "identity_conflict", "source_pending", "never_used"]
    conversations: list[ConversationRow]
