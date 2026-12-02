@echo off
rem Open the agent journal in the browser (Datasette via uvx, nothing to install).
uvx datasette "%~dp0store\agentlog.sqlite" --open --setting default_page_size 200 %*
