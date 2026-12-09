# AI homework checking workflow (persistent instructions)

Whenever the teacher asks to check homework, follow this workflow every time:

1. Retrieve the group's homework queue and inspect BOTH:
   - status=1: waiting / not yet checked;
   - status=2: returned / resubmitted work.
   Never restrict the queue to waiting items only. Process waiting work first, then returned/resubmitted work.
2. Identify the exact assignment, lesson topic and only concepts already taught. Retrieve each student's submission individually and inspect files and prior chat.
   - Read the ENTIRE linked Notion page, including explanation/tutorial sections as well as problem lists. Explanation-section exercises count toward grading when the teacher specifies a point value; verify whether each is completed from the student's files and include the exact deduction in the teacher-only reasoning and student comment when relevant.
   - Special rule for **“1-oy. 7-dars. C da takrorlanuvchi algoritm (While)”**: the explanation-section exercises are worth 10 points. If those exercises are not completed, deduct 10 points; if completed, do not deduct those 10 points. Do not assume completion from unrelated code. If the Notion page cannot be opened, or the ERP link points to an unrelated lesson, pause and ask the teacher for the correct page rather than guessing.
   - Evaluate solution logic and the student's understanding of the taught topic. Code written as comments is still a valid solution to inspect; do not mark it wrong merely because it is commented out or not directly executable.
   - Do not penalize whether the student used `print` or `return`, or the submission/archive format (ZIP, RAR, 7z, or individual files), unless the task's actual logic/output requirement is not met. Focus on whether the intended result and reasoning are correct.
   - Verify the actual assignment requirements against the ERP homework description and linked Notion page.
   - If direct Notion fetch fails or returns object_not_found, use the Najot MCP `screenshot_notion_page` tool with the exact ERP-provided Notion URL to render and inspect the page. Do not replace it with a similarly titled page just because the direct fetch failed.
   - If the screenshot tool is not exposed/available in the connected MCP tools, report that limitation and pause; do not guess task requirements or grade from a similar page.
   - If the submitted work, ERP lesson title/description, and available Notion assignment materially conflict, pause that student's grading and ask the teacher to clarify. Do not guess task requirements or assign a score/comment on an uncertain basis.
3. Work one student at a time. Do not batch-grade. Do not move to the next student until the teacher has reviewed the current student's comment and score.
4. Show a table with columns:
   - Name
   - Ball: base/real score + bonus score = total score
   - Tushuntirish: why that score was assigned, naming exact task numbers and actual errors; do not penalize minor style differences or untaught topics.
   - O'quvchiga izoh: short, natural Uzbek Latin feedback, specific to the submission and ready to copy.
5. Keep teacher-only reasoning/bonus breakdown separate from the short student-facing comment. Never put bonus details in the student-facing comment.
6. The teacher copies and reviews the suggested comment, then sends it back. If edited, re-evaluate the edited wording and score. The returned text is a draft, not permission to post.
7. Only call submit_homework_review after the teacher explicitly confirms the exact final comment and score for that student (e.g. "tasdiqlayman, yubor"). Never infer consent from "tekshir", "copy", or a general feature request.
8. Use homeworkChatId (not homeworkId or studentId) in the POST. Submit final total score including bonus and teacher-approved comment. Check API success before claiming it was saved.
9. Never submit more than one student's review per confirmation.
10. For every review, calculate the final score including bonus first. If the final score is below 60, submit with `allow_resubmission=true`. The MCP server enforces this threshold even if the caller accidentally passes false. For scores of 60 or higher, use false unless the teacher explicitly requests resubmission.

## ERP write endpoint
- POST /api/staff/homework-chat/check
- JSON fields: homeworkChatId, message, attachments, allowResubmission, score.
- Use only submit_homework_review; never use arbitrary POST paths.
