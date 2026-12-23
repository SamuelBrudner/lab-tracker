import * as React from "react";

import { AgentAccessPage } from "./features/agent-access.jsx";
import { Dashboard } from "./features/dashboard-projects.jsx";
import { BatchReviewPage, PendingBatchBanner } from "./features/batches.jsx";
import { DevicesPage } from "./features/devices.jsx";
import { EnrollPage } from "./features/enroll.jsx";
import { GraphDraftDetailCard } from "./features/graph-drafts.jsx";
import { GoalDetailCard } from "./features/goals/GoalDetailCard.jsx";
import { ProjectGraphExplorer } from "./features/project-graph.jsx";
import { VisualizationDetailCard } from "./features/analysis/VisualizationDetailCard.jsx";
import { DatasetDetailCard } from "./features/datasets/index.js";
import { KioskCaptureCard, isKioskSearch } from "./features/bench-capture/KioskCapture.jsx";
import { MobileCaptureCard } from "./features/mobile-capture.jsx";
import { MemberOnboardingPage } from "./features/member-onboarding.jsx";
import { NoteDetailCard } from "./features/notes.jsx";
import { OnboardingPage } from "./features/onboarding.jsx";
import { QuestionDetailCard } from "./features/questions/QuestionDetailCard.jsx";
import { SessionDetailCard } from "./features/sessions/index.js";
import { UsersPage } from "./features/users.jsx";
import { WorkspaceHome } from "./features/workspace/WorkspaceHome.jsx";
import { useAnalysisWorkflow } from "./hooks/useAnalysisWorkflow.js";
import { useAuthSession } from "./hooks/useAuthSession.js";
import { useDatasetWorkflow } from "./hooks/useDatasetWorkflow.js";
import { DraftOwner } from "./hooks/useLocalDraft.js";
import { useNoteActions } from "./hooks/useNoteActions.js";
import { useProjectActions } from "./hooks/useProjectActions.js";
import { useProjectNoteData } from "./hooks/useProjectNoteData.js";
import { useProjectSessionData } from "./hooks/useProjectSessionData.js";
import { useProjectAccess } from "./hooks/useProjectAccess.js";
import { useProjectWorkspaceData } from "./hooks/useProjectWorkspaceData.js";
import { useProjectWorkspaceForms } from "./hooks/useProjectWorkspaceForms.js";
import { useQuestionActions } from "./hooks/useQuestionActions.js";
import { useSessionActions } from "./hooks/useSessionActions.js";
import {
  AppHeader,
  AuthForm,
  FlashMessages,
  UpdateAvailableBanner,
  UnknownRouteCard,
  WorkflowCoverageCard,
} from "./shared/ui.jsx";
import { isContextualProjectReady, useAppRoute } from "./shared/routing.jsx";
import { droppedUploadsMessage, installOfflineRetry } from "./shared/register-sw.js";
import { PendingUploadsBadge } from "./shared/upload-status.jsx";
import { apiRequest } from "./shared/api.js";

function App({ onReloadForUpdate = null }) {
  const { navigate, replace, route } = useAppRoute();
  const [busy, setBusy] = React.useState(false);
  const [message, setMessage] = React.useState("");
  const [error, setError] = React.useState("");

  const setFlash = React.useCallback((nextMessage, nextError = "") => {
    setMessage(nextMessage);
    setError(nextError);
  }, []);

  const auth = useAuthSession({ replace, setBusy, setFlash });
  // Sign-out and account changes discard all in-memory editors, including
  // forms on routes the new user hasn't visited. Token refresh keeps them.
  return (
    <DraftOwner.Provider value={auth.user?.user_id}>
      <AccountWorkspace
        key={auth.authEnabled && !auth.token ? "" : auth.user?.user_id || ""}
        auth={auth}
        busy={busy}
        error={error}
        message={message}
        navigate={navigate}
        onReloadForUpdate={onReloadForUpdate}
        replace={replace}
        route={route}
        setBusy={setBusy}
        setFlash={setFlash}
      />
    </DraftOwner.Provider>
  );
}

function AccountWorkspace({
  auth,
  busy,
  error,
  message,
  navigate,
  onReloadForUpdate,
  replace,
  route,
  setBusy,
  setFlash,
}) {
  const isHomeRoute = route.kind === "home";
  const isMemberOnboardingRoute = route.kind === "member-onboarding";
  const captureProjectId = (() => {
    if (route.kind !== "capture") {
      return "";
    }
    try {
      return new URLSearchParams(window.location.search).get("project_id") || "";
    } catch {
      return "";
    }
  })();
  // `/app/capture?kiosk=1`: the bench scan station, with no app chrome.
  const isKioskCapture = route.kind === "capture" && isKioskSearch();
  const isFocusedReviewRoute = route.kind === "batch";
  const showDashboard =
    !isKioskCapture &&
    route.kind !== "graph" &&
    !isFocusedReviewRoute &&
    route.kind !== "setup" &&
    !isMemberOnboardingRoute;
  const needsProjectData =
    isHomeRoute || route.kind === "capture" || route.kind === "batches" || isMemberOnboardingRoute;
  const apiEnabled = auth.authChecked && (!auth.authEnabled || Boolean(auth.token));
  const ownerId = auth.user?.user_id || "";
  React.useEffect(() => {
    if (!auth.authChecked) {
      return undefined;
    }
    return installOfflineRetry({
      // Drain only under the active session's identity; queued jobs owned by a
      // different (or no) user are held/skipped, never submitted under this token.
      // With auth disabled there is no token; the /auth/me owner alone drains.
      getSession: () => ({ token: auth.token, ownerId, authEnabled: auth.authEnabled }),
      onDropped: (dropped) => {
        setFlash("", droppedUploadsMessage(dropped));
      },
    });
  }, [auth.authChecked, auth.authEnabled, auth.token, ownerId, setFlash]);
  const [memberUsername, setMemberUsername] = React.useState("");
  const [memberRole, setMemberRole] = React.useState("contributor");
  const workspaceData = useProjectWorkspaceData({
    enabled: apiEnabled,
    loadProjectData: needsProjectData,
    token: auth.token,
    setBusy,
    setFlash,
  });
  const workspaceProjects = workspaceData.projects;
  const selectedWorkspaceProjectId = workspaceData.selectedProjectId;
  const setSelectedWorkspaceProjectId = workspaceData.setSelectedProjectId;
  React.useEffect(() => {
    const contextualProjectId = isMemberOnboardingRoute ? route.projectId : captureProjectId;
    if (
      contextualProjectId &&
      workspaceProjects.some((project) => project.project_id === contextualProjectId) &&
      selectedWorkspaceProjectId !== contextualProjectId
    ) {
      setSelectedWorkspaceProjectId(contextualProjectId);
    }
  }, [
    captureProjectId,
    isMemberOnboardingRoute,
    route.projectId,
    workspaceProjects,
    selectedWorkspaceProjectId,
    setSelectedWorkspaceProjectId,
  ]);
  const noteData = useProjectNoteData({
    enabled: isHomeRoute && apiEnabled,
    selectedProjectId: workspaceData.selectedProjectId,
    setFlash,
    token: auth.token,
  });
  const sessionData = useProjectSessionData({
    enabled: needsProjectData && apiEnabled,
    selectedProjectId: workspaceData.selectedProjectId,
    setFlash,
    token: auth.token,
  });
  const workspaceForms = useProjectWorkspaceForms({
    collectionsLoaded: workspaceData.collectionsLoaded,
    questions: workspaceData.questions,
    selectedProjectId: workspaceData.selectedProjectId,
  });
  const scopedProjectId =
    (isMemberOnboardingRoute ? route.projectId : captureProjectId) || workspaceData.selectedProjectId;
  const projectAccess = useProjectAccess(scopedProjectId, {
    token: auth.token,
    user: auth.user,
    enabled: apiEnabled,
    includeMembers: showDashboard,
  });
  const projectMembers = projectAccess.members;
  const selectedProjectRole = projectAccess.role;
  const canContributeToProject = projectAccess.canContribute;
  const canManageProjectMembers = projectAccess.canManage;
  const refreshProjectMembers = projectAccess.refresh;

  async function handleAddProjectMember(event) {
    event.preventDefault();
    if (!canManageProjectMembers || !workspaceData.selectedProjectId || !memberUsername.trim()) {
      return;
    }
    setBusy(true);
    setFlash("", "");
    try {
      await apiRequest(`/projects/${workspaceData.selectedProjectId}/members`, {
        body: { username: memberUsername.trim(), role: memberRole },
        method: "POST",
        token: auth.token,
      });
      setMemberUsername("");
      await refreshProjectMembers();
      setFlash("Project member updated.");
    } catch (err) {
      setFlash("", err.message || "Failed to update project member.");
    } finally {
      setBusy(false);
    }
  }

  async function handleUpdateProjectMember(userId, role) {
    if (!canManageProjectMembers || !workspaceData.selectedProjectId) {
      return;
    }
    setBusy(true);
    setFlash("", "");
    try {
      await apiRequest(`/projects/${workspaceData.selectedProjectId}/members/${userId}`, {
        body: { role },
        method: "PATCH",
        token: auth.token,
      });
      await refreshProjectMembers();
      setFlash("Project member updated.");
    } catch (err) {
      setFlash("", err.message || "Failed to update project member.");
    } finally {
      setBusy(false);
    }
  }

  async function handleRemoveProjectMember(userId) {
    if (!canManageProjectMembers || !workspaceData.selectedProjectId) {
      return;
    }
    setBusy(true);
    setFlash("", "");
    try {
      await apiRequest(`/projects/${workspaceData.selectedProjectId}/members/${userId}`, {
        method: "DELETE",
        token: auth.token,
      });
      await refreshProjectMembers();
      setFlash("Project member removed.");
    } catch (err) {
      setFlash("", err.message || "Failed to remove project member.");
    } finally {
      setBusy(false);
    }
  }
  const projectActions = useProjectActions({
    token: auth.token,
    canWrite: auth.canWrite,
    refreshProjects: workspaceData.refreshProjects,
    setBusy,
    setFlash,
    setSelectedProjectId: workspaceData.setSelectedProjectId,
  });
  const questionActions = useQuestionActions({
    token: auth.token,
    canWrite: canContributeToProject,
    selectedProjectId: workspaceData.selectedProjectId,
    refreshProjectData: workspaceData.refreshProjectData,
    setBusy,
    setFlash,
    questionText: workspaceForms.questionText,
    clearSavedQuestion: workspaceForms.clearSavedQuestion,
    questionType: workspaceForms.questionType,
    questionHypothesis: workspaceForms.questionHypothesis,
    questionParentIds: workspaceForms.questionParentIds,
  });
  const noteActions = useNoteActions({
    token: auth.token,
    canWrite: canContributeToProject,
    selectedProjectId: workspaceData.selectedProjectId,
    refreshProjectCounts: workspaceData.refreshProjectCounts,
    refreshRecentNotes: noteData.refreshRecentNotes,
    setBusy,
    setFlash,
    noteText: workspaceForms.noteText,
    setNoteText: workspaceForms.setNoteText,
  });
  const sessionActions = useSessionActions({
    token: auth.token,
    canWrite: canContributeToProject,
    selectedProjectId: workspaceData.selectedProjectId,
    refreshActiveSessions: sessionData.refreshActiveSessions,
    setBusy,
    setFlash,
    setSessions: sessionData.setSessions,
    sessionType: workspaceForms.sessionType,
    sessionPrimaryQuestionId: workspaceForms.sessionPrimaryQuestionId,
  });
  const dataset = useDatasetWorkflow({
    token: auth.token,
    canWrite: canContributeToProject,
    selectedProjectId: workspaceData.selectedProjectId,
    questions: workspaceData.questions,
    datasets: workspaceData.stagedDatasets,
    refreshProjectData: workspaceData.refreshProjectData,
    setBusy,
    setFlash,
  });
  const analysis = useAnalysisWorkflow({
    enabled: isHomeRoute && apiEnabled,
    token: auth.token,
    canWrite: canContributeToProject,
    selectedProjectId: workspaceData.selectedProjectId,
    setBusy,
    setFlash,
  });
  const dashboardProps = {
    projects: workspaceData.projects,
    projectLocked: Boolean(captureProjectId),
    questionCount: workspaceData.questionCount,
    datasetCount: workspaceData.datasetCount,
    noteCount: workspaceData.noteCount,
    selectedProjectId: workspaceData.selectedProjectId,
    onSelectedProjectChange: (event) => workspaceData.setSelectedProjectId(event.target.value),
    canWrite: auth.canWrite,
    busy,
    projectName: projectActions.projectName,
    projectDescription: projectActions.projectDescription,
    onProjectNameChange: (event) => projectActions.setProjectName(event.target.value),
    onProjectDescriptionChange: (event) =>
      projectActions.setProjectDescription(event.target.value),
    onRestoreProjectDescription: projectActions.setProjectDescription,
    onRestoreProjectName: projectActions.setProjectName,
    onCreateProject: projectActions.handleCreateProject,
    onOpenGraph: () => navigate("/app/graph"),
    onOpenBatches: () => navigate("/app/batches"),
    projectMembers,
    membersError: projectAccess.membersError,
    canManageProjectMembers,
    memberUsername,
    memberRole,
    onMemberUsernameChange: (event) => setMemberUsername(event.target.value),
    onMemberRoleChange: (event) => setMemberRole(event.target.value),
    onAddProjectMember: handleAddProjectMember,
    onUpdateProjectMember: handleUpdateProjectMember,
    onRemoveProjectMember: handleRemoveProjectMember,
  };

  const isCaptureRoute = route.kind === "capture";
  const contextualProjectReady = isContextualProjectReady({
    projectId: captureProjectId || (isMemberOnboardingRoute ? route.projectId : ""),
    projects: workspaceData.projects,
    projectsLoaded: workspaceData.projectsLoaded,
    selectedProjectId: workspaceData.selectedProjectId,
  });

  return (
    <div
      className={`app-shell${isCaptureRoute ? " capture-app-shell" : ""}${
        isFocusedReviewRoute ? " review-app-shell" : ""
      }${isKioskCapture ? " kiosk-app-shell" : ""}`}
    >
      {isKioskCapture ? null : (
        <AppHeader
          activeKind={route.kind}
          authEnabled={auth.authEnabled}
          navigate={navigate}
          user={auth.user}
          onLogout={auth.handleLogout}
        />
      )}

      <UpdateAvailableBanner onReload={onReloadForUpdate} />
      <FlashMessages message={message} error={error} />
      {auth.persistenceDegraded ? (
        <p className="flash warning" role="status">
          Your session is active but couldn’t be saved on this device — you may
          need to sign in again after closing this tab.
        </p>
      ) : null}
      <PendingUploadsBadge />
      {isKioskCapture ? null : (
        <PendingBatchBanner enabled={apiEnabled} token={auth.token} navigate={navigate} />
      )}

      {!auth.authChecked ? (
        <section className="grid">
          <WorkflowCoverageCard />
        </section>
      ) : route.kind === "enroll" ? (
        // Pairing happens before the phone has a token; bypass the login form
        // and the workspace shell, render the enroll page directly.
        <section className="grid">
          <EnrollPage
            persistTokenForReload={auth.persistTokenForReload}
            replace={replace}
            setFlash={setFlash}
          />
        </section>
      ) : auth.authEnabled && !auth.token ? (
        <section className="grid">
          <AuthForm
            authBootstrapStatus={auth.authBootstrapStatus}
            authBootstrapToken={auth.authBootstrapToken}
            authInviteEmail={auth.authInviteEmail}
            authInviteToken={auth.authInviteToken}
            authMode={auth.authMode}
            authUsername={auth.authUsername}
            authPassword={auth.authPassword}
            authPasswordConfirmation={auth.authPasswordConfirmation}
            authBusy={auth.authBusy}
            onBootstrapTokenChange={(event) => auth.setAuthBootstrapToken(event.target.value)}
            onSubmit={auth.handleAuthSubmit}
            onUsernameChange={(event) => auth.setAuthUsername(event.target.value)}
            onPasswordChange={(event) => auth.setAuthPassword(event.target.value)}
            onPasswordConfirmationChange={(event) =>
              auth.setAuthPasswordConfirmation(event.target.value)
            }
            onToggleMode={() =>
              auth.setAuthMode((current) =>
                current === "login" ? "register" : "login"
              )
            }
          />
          <WorkflowCoverageCard />
        </section>
      ) : (
        <section className="grid">
          {isKioskCapture && contextualProjectReady ? (
            <KioskCaptureCard
              token={auth.token}
              ownerId={ownerId}
              authEnabled={auth.authEnabled}
              canWrite={canContributeToProject}
              accessStatus={projectAccess.status}
              projects={workspaceData.projects}
              selectedProjectId={captureProjectId || workspaceData.selectedProjectId}
              onSelectedProjectChange={workspaceData.setSelectedProjectId}
              sessions={sessionData.sessions}
              sessionsLoading={sessionData.loading}
              navigate={navigate}
            />
          ) : isCaptureRoute && contextualProjectReady ? (
            <MobileCaptureCard
              token={auth.token}
              ownerId={ownerId}
              authEnabled={auth.authEnabled}
              canWrite={canContributeToProject}
              projects={workspaceData.projects}
              selectedProjectId={captureProjectId || workspaceData.selectedProjectId}
              onSelectedProjectChange={workspaceData.setSelectedProjectId}
              questions={workspaceData.questions}
              datasets={workspaceData.datasets}
              sessions={sessionData.sessions}
              sessionsLoading={sessionData.loading}
              navigate={navigate}
              setBusy={setBusy}
              setFlash={setFlash}
              refreshProjectCounts={workspaceData.refreshProjectCounts}
            />
          ) : isCaptureRoute ? (
            <article className="card span-12">
              <h2>Capture</h2>
              <p className="subtle">Loading the selected project context…</p>
            </article>
          ) : null}

          {isHomeRoute ? (
            <WorkspaceHome
              auth={auth}
              busy={busy}
              navigate={navigate}
              workspaceData={workspaceData}
              workspaceForms={workspaceForms}
              projectActions={projectActions}
              questionActions={questionActions}
              noteActions={noteActions}
              noteData={noteData}
              sessionActions={sessionActions}
              sessionData={sessionData}
              dataset={dataset}
              analysis={analysis}
              projectMembers={projectMembers}
              projectAccess={{
                canContribute: canContributeToProject,
                canManageMembers: canManageProjectMembers,
                membersError: projectAccess.membersError,
                memberRole,
                memberUsername,
                onAddMember: handleAddProjectMember,
                onMemberRoleChange: (event) => setMemberRole(event.target.value),
                onMemberUsernameChange: (event) => setMemberUsername(event.target.value),
                onRemoveMember: handleRemoveProjectMember,
                onUpdateMember: handleUpdateProjectMember,
                role: selectedProjectRole,
              }}
            />
          ) : showDashboard ? (
            <Dashboard {...dashboardProps} />
          ) : null}

          {route.kind === "setup" ? (
            <OnboardingPage
              token={auth.token}
              user={auth.user}
              projects={workspaceData.projects}
              selectedProjectId={workspaceData.selectedProjectId}
              setSelectedProjectId={workspaceData.setSelectedProjectId}
              refreshProjects={workspaceData.refreshProjects}
              canWrite={auth.canWrite}
              canManageSchedule={canContributeToProject}
              navigate={navigate}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : null}

          {isMemberOnboardingRoute && contextualProjectReady ? (
            <MemberOnboardingPage
              token={auth.token}
              projectId={route.projectId}
              project={workspaceData.projects.find((item) => item.project_id === route.projectId) || null}
              projectAccess={{
                canContribute: canContributeToProject,
                canManage: canManageProjectMembers,
                role: selectedProjectRole,
              }}
              questions={workspaceData.questions.filter(
                (question) => question.project_id === route.projectId
              )}
              navigate={navigate}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : isMemberOnboardingRoute ? (
            <article className="card span-12">
              <h2>Orient to this project</h2>
              <p className="subtle">Loading the selected project context…</p>
            </article>
          ) : null}

          {route.kind === "devices" ? (
            <DevicesPage
              token={auth.token}
              canWrite={Boolean(auth.user)}
              navigate={navigate}
              setFlash={setFlash}
              projects={workspaceData.projects}
              selectedProjectId={workspaceData.selectedProjectId}
            />
          ) : null}

          {route.kind === "agents" ? (
            <AgentAccessPage
              token={auth.token}
              user={auth.user}
              authEnabled={auth.authEnabled}
              selectedProject={workspaceData.selectedProject}
              navigate={navigate}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : null}

          {route.kind === "users" ? (
            <UsersPage
              token={auth.token}
              canManageUsers={auth.user?.role === "admin"}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : null}

          {route.kind === "graph" ? (
            <ProjectGraphExplorer
              token={auth.token}
              projects={workspaceData.projects}
              selectedProjectId={workspaceData.selectedProjectId}
              onSelectedProjectChange={(event) =>
                workspaceData.setSelectedProjectId(event.target.value)
              }
              navigate={navigate}
              setFlash={setFlash}
            />
          ) : null}

          {route.kind === "batches" ? (
            <BatchReviewPage
              token={auth.token}
              user={auth.user}
              canWrite={canContributeToProject}
              projects={workspaceData.projects}
              selectedProjectId={workspaceData.selectedProjectId}
              onSelectedProjectChange={(event) =>
                workspaceData.setSelectedProjectId(event.target.value)
              }
              navigate={navigate}
              canManageGraph={canContributeToProject}
              canManageProject={canManageProjectMembers}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : null}

          {route.kind === "question" ? (
            <QuestionDetailCard
              token={auth.token}
              questionId={route.questionId}
              user={auth.user}
              projects={workspaceData.projects}
              questions={workspaceData.questions}
              navigate={navigate}
              onSetActiveProject={workspaceData.setSelectedProjectId}
              canWrite={canContributeToProject}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : null}

          {route.kind === "note" ? (
            <NoteDetailCard
              token={auth.token}
              noteId={route.noteId}
              user={auth.user}
              projects={workspaceData.projects}
              navigate={navigate}
              onSetActiveProject={workspaceData.setSelectedProjectId}
              canWrite={canContributeToProject}
              setBusy={setBusy}
              setFlash={setFlash}
            />
          ) : null}

          {route.kind === "graph-draft" ? (
            <GraphDraftDetailCard
              token={auth.token}
              changeSetId={route.changeSetId}
              navigate={navigate}
              canWrite={canContributeToProject}
              canManageGraph={canManageProjectMembers}
              user={auth.user}
              setBusy={setBusy}
              setFlash={setFlash}
              backPath={(() => {
                try {
                  const value = new URLSearchParams(window.location.search).get("return_to") || "";
                  return value.startsWith("/app/") ? value : "/app";
                } catch {
                  return "/app";
                }
              })()}
            />
          ) : null}

          {route.kind === "batch" ? (
            <GraphDraftDetailCard
              token={auth.token}
              changeSetId={route.changeSetId}
              navigate={navigate}
              canWrite={canContributeToProject}
              canManageGraph={canManageProjectMembers}
              user={auth.user}
              setBusy={setBusy}
              setFlash={setFlash}
              backPath="/app/batches"
            />
          ) : null}

          {route.kind === "session" ? (
            <SessionDetailCard
              key={route.sessionId}
              token={auth.token}
              sessionId={route.sessionId}
              user={auth.user}
              projects={workspaceData.projects}
              navigate={navigate}
              onSetActiveProject={workspaceData.setSelectedProjectId}
              canWrite={canContributeToProject}
              onCloseSession={sessionActions.handleCloseSession}
              onPromoteSession={sessionActions.handlePromoteSession}
            />
          ) : null}

          {route.kind === "dataset" ? (
            <DatasetDetailCard
              token={auth.token}
              datasetId={route.datasetId}
              projects={workspaceData.projects}
              navigate={navigate}
              onSetActiveProject={workspaceData.setSelectedProjectId}
            />
          ) : null}

          {route.kind === "visualization" ? (
            <VisualizationDetailCard
              key={route.vizId}
              token={auth.token}
              vizId={route.vizId}
              navigate={navigate}
            />
          ) : null}

          {route.kind === "goal" ? (
            <GoalDetailCard token={auth.token} goalId={route.goalId} navigate={navigate} />
          ) : null}

          {route.kind === "unknown" ? (
            <UnknownRouteCard pathname={route.pathname} navigate={navigate} />
          ) : null}
        </section>
      )}

      {busy ? <p className="subtle">Syncing...</p> : null}
    </div>
  );
}

export { App };
