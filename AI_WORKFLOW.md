# AI homework checking workflow (persistent instructions)

Whenever the teacher asks to check homework, follow this workflow every time:

1. Retrieve the group's homework queue and inspect BOTH:
   - status=1: waiting / not yet checked;
   - status=2: returned / resubmitted work.
   Never restrict the queue to waiting items only. Process waiting work first, then returned/resubmitted work.
2. Identify the exact assignment, lesson topic and only concepts already taught. Retrieve each student's submission individually and inspect files and prior chat.
   - Verify the actual assignment requirements against the ERP homework description and linked Notion page.
   - If an ERP Notion link is inaccessible, search the connected Notion workspace for the exact assignment. Do not substitute a similarly titled page unless its content matches.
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

## ERP write endpoint
- POST /api/staff/homework-chat/check
- JSON fields: homeworkChatId, message, attachments, allowResubmission, score.
- Use only submit_homework_review; never use arbitrary POST paths.
