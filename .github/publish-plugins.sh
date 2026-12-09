#!/usr/bin/env bash
# 将已验证的插件文件树发布到独立分发分支和不可变版本标签。
set -euo pipefail

if [[ "$#" -ne 2 || ! "$2" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo 'Usage: bash .github/publish-plugins.sh <plugin-directory> <X.Y.Z>' >&2
  exit 2
fi

package=$(cd "$1" && pwd -P)
version=$2
main_ref=refs/heads/main
branch_ref=refs/heads/plugin-distribution
tag_ref=refs/tags/plugins-v$version
source_commit=$(git rev-parse HEAD)
git_dir=$(git rev-parse --absolute-git-dir)

if [[ ! -f "$package/.agents/plugins/marketplace.json" ||
      ! -f "$package/.claude-plugin/marketplace.json" ||
      ! -f "$package/claude/.claude-plugin/plugin.json" ||
      ! -f "$package/codex/plugin.json" ||
      ! -f "$package/stdio/server.py" ||
      ! -f "$package/stdio/uv.lock" ]]; then
  echo 'The distribution is missing a marketplace, plugin manifest, or standalone server.' >&2
  exit 1
fi

# 单独的索引只包含打包目录，避免携带检出仓库中的开发文件。
index_dir=$(mktemp -d)
trap 'rm -f "$index_dir/index"; rmdir "$index_dir"' EXIT
export GIT_INDEX_FILE="$index_dir/index"
git -C "$package" --git-dir="$git_dir" --work-tree="$package" \
  -c core.autocrlf=false add --force --all
tree=$(git write-tree)

remote_refs=$(git ls-remote --refs origin "$main_ref" "$branch_ref" "$tag_ref")
remote_main=$(awk -v ref="$main_ref" '$2 == ref { print $1 }' <<< "$remote_refs")
remote_branch=$(awk -v ref="$branch_ref" '$2 == ref { print $1 }' <<< "$remote_refs")
remote_tag=$(awk -v ref="$tag_ref" '$2 == ref { print $1 }' <<< "$remote_refs")

parent=
if [[ -n "$remote_branch" ]]; then
  git fetch --no-tags origin "$branch_ref"
  parent=$(git rev-parse --verify FETCH_HEAD^{commit})
fi

if [[ -n "$remote_tag" ]]; then
  git fetch --no-tags origin "$tag_ref"
  tagged_commit=$(git rev-parse --verify FETCH_HEAD^{commit})
  if [[ "$(git rev-parse "$tagged_commit^{tree}")" != "$tree" ]]; then
    echo "plugins-v$version already points to different contents. Bump the version to publish changes." >&2
    exit 1
  fi
  if [[ -z "$parent" ]] || ! git merge-base --is-ancestor "$tagged_commit" "$parent"; then
    echo "plugins-v$version is missing from the distribution branch history." >&2
    exit 1
  fi
  echo "plugins-v$version is already published."
  exit 0
fi

if [[ "$source_commit" != "$remote_main" ]]; then
  echo 'This build is no longer at the tip of main. Dispatch a new build from main.' >&2
  exit 1
fi

commit_args=("$tree")
if [[ -n "$parent" ]]; then
  commit_args+=(-p "$parent")
fi
commit=$(git -c 'user.name=github-actions[bot]' \
  -c 'user.email=41898282+github-actions[bot]@users.noreply.github.com' \
  commit-tree "${commit_args[@]}" \
  -m "Publish CLI Agent Runner plugins v$version" -m "Source: $source_commit")
git push --atomic origin "$commit:$branch_ref" "$commit:$tag_ref"
