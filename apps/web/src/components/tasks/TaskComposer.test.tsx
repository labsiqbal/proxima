import "@testing-library/jest-dom/vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { TaskComposer } from "./TaskComposer";

const mocks = vi.hoisted(() => ({
	getCommandCatalog: vi.fn(),
	listReferenceFiles: vi.fn(),
	listArtifacts: vi.fn(),
	uploadFile: vi.fn(),
}));

vi.mock("../../api/commands", () => ({
	getCommandCatalog: mocks.getCommandCatalog,
}));

vi.mock("../../api/files", () => ({
	listReferenceFiles: mocks.listReferenceFiles,
	listArtifacts: mocks.listArtifacts,
	uploadFile: mocks.uploadFile,
}));

const project = { slug: "acme", name: "Acme", path: "/acme" };
const profile = { id: 1, name: "Builder", runner_id: "runner-a" };

function renderComposer() {
	const onSubmit = vi.fn().mockResolvedValue(7);
	render(
		<TaskComposer
			token="token"
			projects={[project as never]}
			activeProject={project as never}
			activeProfile={profile as never}
			profiles={[profile as never]}
			onActiveProject={vi.fn()}
			onActiveProfile={vi.fn()}
			onManageProjects={vi.fn()}
			onSubmit={onSubmit}
			onCreated={vi.fn()}
		/>,
	);
	return { onSubmit };
}

describe("TaskComposer generate menu", () => {
	beforeEach(() => {
		vi.clearAllMocks();
		mocks.getCommandCatalog.mockResolvedValue({ groups: [] });
		mocks.listReferenceFiles.mockResolvedValue({ files: [], truncated: false });
		mocks.listArtifacts.mockResolvedValue({ artifacts: [] });
	});

	// A Task brief only routes image/design media kinds — a Video item would
	// silently start a plain agent task with literal "/video" text, so the
	// menu must not promise it.
	it("offers image and design media tasks, never video", async () => {
		const user = userEvent.setup();
		renderComposer();

		await user.click(screen.getByRole("button", { name: "Add" }));

		await waitFor(() =>
			expect(
				screen.getByRole("menuitem", { name: /Image/ }),
			).toBeInTheDocument(),
		);
		expect(
			screen.getByRole("menuitem", { name: /Design draft/ }),
		).toBeInTheDocument();
		expect(
			screen.queryByRole("menuitem", { name: /Video/ }),
		).not.toBeInTheDocument();
	});
});
