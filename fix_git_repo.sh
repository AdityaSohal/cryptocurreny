#!/bin/bash
set -e  # stop immediately if any command fails

echo "=================================================="
echo "  Resetting git history to drop venv/ and other"
echo "  large/generated files from tracking"
echo "=================================================="

# 1. Sanity check: make sure .gitignore exists and has the right entries
if [ ! -f .gitignore ]; then
  echo "ERROR: .gitignore not found in current directory. Aborting."
  exit 1
fi

echo ""
echo "Current .gitignore contents:"
cat .gitignore
echo ""

read -p "Does this look correct? Continue with full history reset? (y/n) " confirm
if [ "$confirm" != "y" ]; then
  echo "Aborted. No changes made."
  exit 0
fi

# 2. Remove old git history entirely
echo ""
echo "Removing old .git directory..."
rm -rf .git

# 3. Start a fresh repo
echo "Initializing fresh git repo..."
git init

# 4. Stage everything (gitignore will exclude venv, models, scalers, logs)
git add .gitignore
git add .

# 5. Show what's about to be committed so you can eyeball it
echo ""
echo "Files staged for commit (spot-check that venv/ is NOT in this list):"
git status --short | head -50
echo ""

read -p "Proceed with commit and force-push? (y/n) " confirm2
if [ "$confirm2" != "y" ]; then
  echo "Aborted before commit. Your files are staged but not committed."
  exit 0
fi

# 6. Commit
git commit -m "Initial commit (clean, venv excluded)"

# 7. Set branch name
git branch -M main

# 8. Re-add remote (adjust URL if different)
git remote add origin https://github.com/AdityaSohal/cryptocurreny.git

# 9. Force push since the previous push never actually succeeded
echo ""
echo "Pushing to origin/main (force)..."
git push -u origin main --force

echo ""
echo "=================================================="
echo "  Done. Repo size check:"
du -sh .git
echo "=================================================="