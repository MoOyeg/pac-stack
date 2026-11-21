# PAC's work tracker in OpenProject (docs/tracker.md), made to match on every deploy.
# Reads /run/pac-config/tracker.json (non-secret: projects, coordinator login, field,
# status and type names) and /run/secrets/openproject_api_key. Adds or corrects; never
# deletes. Prints names only, never the key.
require "json"

# logical name -> closed; the display names come from tracker.json "statuses".
PAC_STATUSES = [
  ["New", false],
  ["In progress", false],
  ["In review", false],
  ["Blocked", false],
  ["Done", true]
].freeze

# logical key, format, extra attributes (pac.tracker.DEFAULT_FIELDS has the default names)
PAC_FIELDS = [
  ["item_id", "string", { searchable: true, is_filter: true }],
  ["repository", "string", { is_filter: true }],
  ["base_ref", "string", {}],
  ["exit_criteria", "text", {}],
  ["readiness", "string", { is_filter: true }],
  ["criteria_status", "text", {}],
  # Paths a run may change and the commands that must pass, one per line.
  ["scope", "text", {}],
  ["checks", "text", {}],
  # The owner's per-item authorization for one agent run; PAC clears it when the run ends.
  ["run", "bool", { is_filter: true }],
  # Set by PAC when a run needs the owner (a comment that mentions them); cleared when the
  # next run starts.
  ["decision", "bool", { is_filter: true }]
].freeze

OWNER_VIEW = "Needs my decision"

PAC_PERMISSIONS = %i[
  view_project view_work_packages add_work_packages edit_work_packages
  add_work_package_comments manage_work_package_relations manage_subtasks
  change_work_package_status view_project_activity
].freeze

def pac_say(message) = puts("pac: #{message}")

def pac_statuses(names)
  PAC_STATUSES.each_with_index.map do |(logical, closed), index|
    name = names.fetch(logical, logical)
    status = Status.find_or_initialize_by(name:)
    status.is_closed = closed
    status.is_default = (logical == "New") if status.new_record? || logical == "New"
    status.position ||= 100 + index
    if status.changed?
      status.save!
      pac_say "status #{name}"
    end
    status
  end
end

def pac_types(name)
  work_item = Type.find_or_initialize_by(name:)
  if work_item.new_record?
    work_item.is_milestone = false
    work_item.is_in_roadmap = true
    work_item.position = (Type.maximum(:position) || 0) + 1
    work_item.save!
    pac_say "type #{name}"
  end
  { "work_item" => work_item.reload }
end

def pac_role
  role = ProjectRole.find_or_initialize_by(name: "PAC coordinator")
  role.position ||= (ProjectRole.maximum(:position) || 0) + 1
  missing = PAC_PERMISSIONS - role.permissions.map(&:to_sym)
  if role.new_record? || missing.any?
    role.add_permission!(*missing) if role.persisted?
    role.permissions = PAC_PERMISSIONS if role.new_record?
    role.save!
    pac_say "role PAC coordinator (#{PAC_PERMISSIONS.size} permissions)"
  end
  role
end

def pac_workflows(types, statuses, roles)
  added = 0
  types.each_value do |type|
    variant = type.default_variant
    roles.each do |role|
      statuses.each do |from|
        statuses.each do |to|
          next if from == to
          next if Workflow.exists?(type_variant: variant, role:, old_status: from, new_status: to,
                                   author: false, assignee: false)

          Workflow.create!(type_variant: variant, role:, old_status: from, new_status: to,
                           author: false, assignee: false)
          added += 1
        end
      end
    end
  end
  pac_say "#{added} workflow transitions" if added.positive?
end

def pac_fields(types, names)
  PAC_FIELDS.map do |logical, format, extra|
    name = names.fetch(logical)
    field = WorkPackageCustomField.find_or_initialize_by(name:)
    if field.new_record?
      field.field_format = format
      field.is_for_all = false
      field.is_required = false
      field.searchable = extra.fetch(:searchable, false)
      field.is_filter = extra.fetch(:is_filter, false)
      Array(extra[:options]).each_with_index do |value, index|
        field.custom_options.build(value:, position: index + 1, default_value: index.zero?)
      end
      field.save!
      pac_say "field #{name}"
    end
    variant = types.fetch("work_item").default_variant
    field.type_variants << variant unless field.type_variants.include?(variant)
    [logical, field]
  end.to_h
end

def pac_coordinator(login, key)
  user = User.find_by(login:) || User.new(
    login:, firstname: "PAC", lastname: "Coordinator",
    mail: "#{login}@example.invalid", language: "en"
  )
  if user.new_record?
    # Signs in only with its API key; this password is never stored anywhere.
    password = "#{SecureRandom.base58(30)}-aA1"
    user.password = password
    user.password_confirmation = password
  end
  user.admin = false
  user.status = :active
  user.force_password_change = false
  user.save!
  if key.present?
    tokens = Token::API.where(user:)
    unless tokens.any? { |token| token.valid_plaintext?(key) }
      tokens.destroy_all
      Token::API.create!(user:, value: Token::API.hash_function(key), token_name: "pac-coordinator")
      pac_say "API key for #{login} installed"
    end
  else
    pac_say "no API key provided for #{login} (PAC_OPENPROJECT_API_KEY)"
  end
  user
end

def pac_project(spec, types, fields, coordinator, role)
  project = Project.find_by(identifier: spec.fetch("identifier"))
  if project.nil?
    result = Projects::CreateService.new(user: User.system).call(
      name: spec.fetch("name"), identifier: spec.fetch("identifier"), public: false,
      workspace_type: "project"
    )
    raise result.message unless result.success?

    project = result.result
    pac_say "project #{project.identifier}"
  end
  modules = %w[work_package_tracking gantt board_view activity]
  missing = modules - project.enabled_module_names
  project.enabled_module_names = project.enabled_module_names | modules if missing.any?
  types.each_value do |type|
    next if ProjectType.exists?(project:, type:)

    ProjectType.create!(project:, type:, variant: type.default_variant)
  end
  fields.each_value do |field|
    project.work_package_custom_fields << field unless project.work_package_custom_fields.include?(field)
  end
  project.save! if project.changed?
  member = Member.find_by(project:, principal: coordinator)
  if member.nil?
    Member.create!(project:, principal: coordinator, roles: [role])
    pac_say "#{coordinator.login} is a #{role.name} in #{project.identifier}"
  elsif member.roles.exclude?(role)
    member.roles << role
  end
  project
end

# A shared view listing the items whose run is waiting on the owner.
def pac_owner_view(project, fields)
  return if Query.exists?(project:, name: OWNER_VIEW)

  decision = fields.fetch("decision")
  readiness = fields.fetch("readiness")
  # Custom-field filters and columns are checked against what the acting user can see.
  User.execute_as(User.system) do
    query = Query.new_default(name: OWNER_VIEW, project:, user: User.system)
    query.public = true
    query.add_filter("cf_#{decision.id}", "=", [OpenProject::Database::DB_VALUE_TRUE])
    query.column_names = [:id, :subject, :status, :"cf_#{readiness.id}", :priority, :updated_at]
    query.sort_criteria = [%w[updated_at desc]]
    query.save!
    View.create!(query:, type: "work_packages_table")
  end
  pac_say "view #{OWNER_VIEW} in #{project.identifier}"
end

def pac_ensure_tracker
  config_path = "/run/pac-config/tracker.json"
  unless File.exist?(config_path)
    pac_say "no tracker configuration; skipping"
    return
  end
  config = JSON.parse(File.read(config_path))
  key = File.exist?("/run/secrets/openproject_api_key") ? File.read("/run/secrets/openproject_api_key").strip : ""
  statuses = pac_statuses(config.fetch("statuses", {}))
  types = pac_types(config.fetch("work_type", "Work item"))
  role = pac_role
  roles = [role, *ProjectRole.where(name: ["Member", "Project admin"])]
  pac_workflows(types, statuses, roles)
  fields = pac_fields(types, config.fetch("fields"))
  coordinator = pac_coordinator(config.fetch("coordinator_login", "pac-coordinator"), key)
  Array(config["projects"]).each do |spec|
    project = pac_project(spec, types, fields, coordinator, role)
    pac_owner_view(project, fields)
  end
  pac_say "tracker configured (#{Array(config['projects']).map { it['identifier'] }.join(', ')})"
end

pac_ensure_tracker
